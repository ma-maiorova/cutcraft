"""Цикл оркестратора с RunContext на сценарных HTTP-ответах: каждая ветка остановки, метрики и run.json.

Сеть не используется: подменяется только model_client.request_json. Клиент, монтажёр и критик работают как есть.
"""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from main import ROOT, UNCHANGED, run
from model_client import ModelError
from run_context import JsonlMetrics, Limits, read_metrics
from runtime_protocols import RunBudgetExceeded

CATALOG = ROOT / "data/sources/open-culture-voices/catalog.json"
MODEL = {"id": "test:free", "pricing": {"prompt": "0", "completion": "0"},
         "architecture": {"input_modalities": ["text", "image"]}, "supported_parameters": ["structured_outputs"]}
USAGE = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
         "completion_tokens_details": {"reasoning_tokens": 5}}
TASK = "Make a short explaining what Open Culture Voices is and why institutions should share heritage openly."


def answer(value, usage=USAGE):
    content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {"model": "provider/actual:free", "choices": [{"message": {"content": content}}], "usage": usage}


def plan_for(catalog, ids=("s4", "s5", "s11")):
    segments = {s["segment_id"]: s for s in catalog["segments"]}
    return {"schema_version": "1.1", "scenes": [
        {"scene_id": f"scene_{n}", "segment_id": sid, "source_start": segments[sid]["start"],
         "source_end": segments[sid]["end"], "caption": f"Caption {n}", "source_quote": segments[sid]["transcript"],
         "selection_reason": "Сценарный выбор для теста"} for n, sid in enumerate(ids, 1)]}


def review(scene_ids, remarks=None):
    remarks = remarks or {}
    items = []
    for sid in scene_ids:
        decision = remarks.get(sid, "accept")
        text = "" if decision == "accept" else "Проверка"
        items.append({"scene_id": sid, "decision": decision, "issue": text, "evidence": text, "requested_change": text})
    return {"schema_version": "1.0", "items": items}


class Script:
    """Сценарий HTTP: ответы по порядку. Лишний запрос — ошибка теста, а не тихий успех."""

    def __init__(self, steps):
        self.steps, self.calls = list(steps), []

    def __call__(self, path, key, timeout, body=None, *, on_status=None):
        self.calls.append((path, timeout))
        if not self.steps:
            raise AssertionError(f"Незапланированный запрос {path}")
        expected, step = self.steps.pop(0)
        if expected != path:
            raise AssertionError(f"Ожидался {expected}, пришёл {path}")
        if isinstance(step, Exception):
            raise step
        result = step() if callable(step) else step
        if on_status is not None:
            on_status(200)
        return result


def models():
    return ("/models", {"data": [MODEL]})


def chat(value, usage=USAGE):
    return ("/chat/completions", answer(value, usage) if not isinstance(value, Exception) and not callable(value) else value)


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "run-1"
        settings = patch("model_client.settings", return_value=("example", "test:free", 60))
        sleep = patch("model_client.time.sleep")
        settings.start()
        self.sleep = sleep.start()
        self.addCleanup(settings.stop)
        self.addCleanup(sleep.stop)
        self.catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
        self.plan = plan_for(self.catalog)
        self.ids = [s["scene_id"] for s in self.plan["scenes"]]
        self.revised = json.loads(json.dumps(self.plan))
        self.revised["scenes"][1]["caption"] = "Various perspectives on open culture"

    def go(self, steps, *, limits=None, error=None):
        script = Script(steps)
        with patch("model_client.request_json", side_effect=script):
            if error is None:
                status = run(TASK, CATALOG, self.out, limits=limits)
                self.assertFalse(script.steps, "Не все запланированные ответы использованы")
                self.check_metrics(script)
                return status, script
            with self.assertRaises(error) as caught:
                run(TASK, CATALOG, self.out, limits=limits)
            self.check_metrics(script)
            return caught.exception, script

    def check_metrics(self, script):
        """Сверка metrics/*.jsonl, run.json → usage и фактических HTTP-запросов в любом исходе запуска."""
        usage = self.read("run.json")["usage"]
        calls = self.calls()
        metadata = read_metrics(self.out / "metrics", "model_metadata")
        stages = read_metrics(self.out / "metrics", "stage")
        if not usage["metrics_complete"]:
            return  # запись метрик сломана намеренно: проверяется отдельно
        sent = sum(1 for path, _ in script.calls if path == "/chat/completions")
        self.assertEqual(len(calls), sent, "каждая выполненная попытка записана один раз, отказ до HTTP — ни разу")
        self.assertEqual(usage["model_attempts"], len(calls))
        self.assertEqual(usage["retries"], sum(c["attempt"] > 1 for c in calls))
        self.assertEqual(usage["metadata_requests"], len(metadata))
        self.assertEqual(len({r["request_id"] for r in calls + metadata}), len(calls) + len(metadata))
        known = [c for c in calls if c["usage_available"]]
        self.assertEqual((usage["attempts_with_usage"], usage["attempts_without_usage"]),
                         (len(known), len(calls) - len(known)))
        self.assertEqual(usage["total_tokens"], sum(c["total_tokens"] for c in known))
        self.assertEqual(usage["tokens_complete"], len(known) == len(calls))
        self.assertEqual(sum(s["model_attempts"] for s in stages), len(calls))
        self.assertTrue(all(c["run_id"] == self.read("run.json")["run_id"] for c in calls + metadata))

    def read(self, name):
        return json.loads((self.out / name).read_text(encoding="utf-8"))

    def calls(self):
        return read_metrics(self.out / "metrics", "chat")

    def stages(self):
        return [(r["stage"], r["iteration"], r["outcome"]) for r in read_metrics(self.out / "metrics", "stage")]

    def events(self):
        return [(e["stage"], e["iteration"], e["state"]) for e in self.read("events.json")["events"]]

    def test_accepted_first_time(self):
        status, script = self.go([models(), chat(self.plan), chat(review(self.ids))])
        self.assertEqual(status, "accepted")
        run_file = self.read("run.json")
        self.assertEqual((run_file["state"], run_file["result_status"], run_file["revisions"]), ("finished", "accepted", 0))
        self.assertEqual(run_file["source_id"], "open-culture-voices")
        self.assertEqual(run_file["artifacts"]["final_plan"], "plan_0.json")
        self.assertEqual([(c["stage"], c["iteration"], c["attempt"], c["outcome"]) for c in self.calls()],
                         [("plan", 0, 1, "success"), ("review", 0, 1, "success")])
        self.assertEqual(self.stages(), [("input", None, "success"), ("plan", 0, "success"), ("plan_check", 0, "success"),
                                         ("review", 0, "success"), ("finish", None, "success")])
        usage = run_file["usage"]
        self.assertEqual((usage["model_attempts"], usage["metadata_requests"], usage["total_tokens"]), (2, 1, 240))
        self.assertTrue(usage["tokens_complete"])
        snapshot = self.read("metrics.json")
        self.assertEqual(snapshot["run_id"], run_file["run_id"])
        self.assertEqual(snapshot["totals"]["known_total_tokens"], 240)
        self.assertEqual(snapshot["totals"]["chat_attempts"], 2)
        self.assertEqual(snapshot["totals"]["result_status"], "accepted")
        self.assertEqual(len(snapshot["http_requests"]), 1)
        self.assertEqual(len(snapshot["stages"]), 5)
        metadata = read_metrics(self.out / "metrics", "model_metadata")
        self.assertEqual([(m["stage"], m["http_status"], m["outcome"]) for m in metadata], [("plan", 200, "success")])
        self.assertFalse((self.out / "plan_1.json").exists())
        self.assertIn(("review", 1, "skipped"), self.events())
        # Метрики и служебные файлы — отдельно от результатов ролей.
        self.assertEqual(self.read("plan_0.json"), self.plan)
        self.assertEqual(set(self.read("review_0.json")), {"schema_version", "items"})

    def test_accepted_after_one_revision_rechecks_only_changed_scene(self):
        status, script = self.go([models(), chat(self.plan), chat(review(self.ids, {"scene_2": "revise_caption"})),
                                  chat(self.revised), chat(review(["scene_2"]))])
        self.assertEqual(status, "accepted")
        self.assertEqual(self.read("plan_1.json"), self.revised)
        self.assertEqual(len(self.read("history.json")), 2)
        self.assertEqual([(c["stage"], c["iteration"]) for c in self.calls()],
                         [("plan", 0), ("review", 0), ("revise", 1), ("review", 1)])
        run_file = self.read("run.json")
        self.assertEqual((run_file["revisions"], run_file["artifacts"]["final_plan"]), (1, "plan_1.json"))
        self.assertEqual(run_file["usage"]["model_attempts"], 4)
        self.assertEqual(len(script.calls), 5)  # каталог моделей запрошен один раз на обе роли

    def test_remark_left_after_revision_goes_to_human(self):
        status, _ = self.go([models(), chat(self.plan), chat(review(self.ids, {"scene_2": "revise_caption"})),
                             chat(self.revised), chat(review(["scene_2"], {"scene_2": "revise_caption"}))])
        self.assertEqual(status, "needs_human_review")
        self.assertEqual(self.read("run.json")["artifacts"]["final_plan"], "plan_1.json")
        self.assertEqual(self.events()[-1], ("finish", None, "done"))

    def test_immediate_handover_makes_no_revision_request(self):
        status, _ = self.go([models(), chat(self.plan), chat(review(self.ids, {"scene_1": "needs_human_review"}))])
        self.assertEqual(status, "needs_human_review")
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.read("run.json")["revisions"], 0)

    def test_studio_keeps_initial_draft_after_invalid_revision(self):
        script = Script([models(), chat(review(self.ids, {"scene_2": "revise_caption"})),
                         chat({"schema_version": "1.1", "scenes": []})])
        with patch("main.choose_timed_plan", return_value=self.plan), patch(
                "model_client.request_json", side_effect=script):
            status = run(TASK, CATALOG, self.out, continuous=True)
        self.assertFalse(script.steps)
        self.assertEqual(status, "needs_human_review")
        self.assertEqual(self.read("run.json")["artifacts"]["final_plan"], "plan_0.json")
        self.assertFalse((self.out / "plan_1.json").exists())
        self.assertIn("Сохранён исходный план", (self.out / "report.html").read_text())

    def test_unchanged_revision_is_not_rechecked(self):
        status, _ = self.go([models(), chat(self.plan), chat(review(self.ids, {"scene_2": "revise_caption"})),
                             chat(self.plan)])
        self.assertEqual(status, "needs_human_review")
        self.assertFalse((self.out / "plan_1.json").exists())
        events = self.read("events.json")["events"]
        check = next(e for e in events if e["stage"] == "revision_check")
        self.assertEqual((check["state"], check["outputs"], check["message"]), ("done", [], UNCHANGED))
        self.assertEqual((events[-2]["stage"], events[-2]["iteration"], events[-2]["state"]), ("review", 1, "skipped"))
        self.assertEqual(self.read("run.json")["artifacts"]["final_plan"], "plan_0.json")
        page = (self.out / "report.html").read_text(encoding="utf-8")
        self.assertIn("Монтажёр вернул план без изменений", page)
        self.assertNotIn("сразу передал", page)

    def test_reason_only_revision_is_not_rechecked(self):
        # Критик просит заменить фрагмент scene_2, монтажёр меняет только selection_reason. Критик это поле не видит:
        # повторная проверка той же сцены выдала бы мнимое исправление за доработку.
        reason_only = json.loads(json.dumps(self.plan))
        reason_only["scenes"][1]["selection_reason"] = "Другое пояснение, сцена та же"
        status, script = self.go([models(), chat(self.plan), chat(review(self.ids, {"scene_2": "replace_segment"})),
                                  chat(reason_only)])
        self.assertEqual(status, "needs_human_review")
        self.assertEqual(self.read("plan_0.json"), self.plan)
        self.assertEqual(self.read("review_0.json")["items"][1]["decision"], "replace_segment")
        self.assertFalse((self.out / "plan_1.json").exists())
        self.assertFalse((self.out / "review_1.json").exists())
        self.assertEqual([(c["stage"], c["iteration"]) for c in self.calls()], [("plan", 0), ("review", 0), ("revise", 1)])
        self.assertEqual(len(script.calls), 4)  # каталог моделей и три обращения к ролям
        run_file = self.read("run.json")
        self.assertEqual((run_file["result_status"], run_file["revisions"], run_file["usage"]["model_attempts"]),
                         ("needs_human_review", 1, 3))
        self.assertEqual({k: run_file["artifacts"][k] for k in ("revised_plan", "revision_review", "final_plan")},
                         {"revised_plan": None, "revision_review": None, "final_plan": "plan_0.json"})
        self.assertEqual(len(self.read("history.json")), 1)
        events = self.read("events.json")["events"]
        check = next(e for e in events if e["stage"] == "revision_check")
        self.assertEqual((check["state"], check["outputs"]), ("done", []))
        self.assertIn("selection_reason", check["message"])
        self.assertIn("scene_2", check["message"])
        skipped = events[-2]
        self.assertEqual((skipped["stage"], skipped["iteration"], skipped["state"]), ("review", 1, "skipped"))
        self.assertIn("selection_reason", skipped["message"])
        self.assertEqual(self.stages()[-3:], [("revise", 1, "success"), ("revision_check", 1, "success"),
                                              ("finish", None, "success")])
        page = (self.out / "report.html").read_text(encoding="utf-8")
        self.assertNotIn("Было → стало", page)
        self.assertNotIn("Повторная проверка · review_1.json", page)
        self.assertIn("Итоговая раскадровка · plan_0.json", page)
        self.assertIn("selection_reason", page)

    def test_hidden_fields_match_reviewer_payload(self):
        # Сравнение доработки опирается на то, что критик не видит selection_reason. Если reviewer начнёт его
        # передавать, этот тест упадёт, и HIDDEN_FROM_REVIEWER нужно пересмотреть.
        from main import HIDDEN_FROM_REVIEWER
        from reviewer import review_payload
        for carried in ((), {"scene_1"}):
            payload = review_payload(TASK, self.catalog, self.plan, carried)
            sent = payload["scenes"] + payload.get("accepted_scenes", [])
            self.assertEqual(len(sent), 3)
            for scene in sent:
                original = next(s for s in self.plan["scenes"] if s["scene_id"] == scene["scene_id"])
                self.assertEqual(set(original) & set(scene), set(original) - set(HIDDEN_FROM_REVIEWER))

    def test_real_revisions_are_rechecked_once(self):
        # Положительные случаи: подпись, допустимые границы, замена фрагмента. Каждая правка видна критику и
        # проверяется повторно один раз; оставшееся замечание после этого уходит человеку без новых запросов.
        segments = {s["segment_id"]: s for s in self.catalog["segments"]}
        caption = json.loads(json.dumps(self.plan))
        caption["scenes"][1]["caption"] = "Various perspectives on open culture"
        bounds = json.loads(json.dumps(self.plan))
        bounds["scenes"][1].update(source_end=41.5, source_quote="With Open Culture Voices")
        replaced = json.loads(json.dumps(self.plan))
        replaced["scenes"][1].update(segment_id="s7", source_start=segments["s7"]["start"],
                                     source_end=segments["s7"]["end"], source_quote=segments["s7"]["transcript"],
                                     caption="A story that opened their eyes", selection_reason="Новый фрагмент")
        cases = (("revise_caption", caption), ("adjust_bounds", bounds), ("replace_segment", replaced))
        for decision, revised in cases:
            for remark_left in (False, True):
                with self.subTest(decision=decision, remark_left=remark_left):
                    self.out = self.out.with_name(f"run-{decision}-{int(remark_left)}")
                    second = review(["scene_2"], {"scene_2": decision} if remark_left else None)
                    status, script = self.go([models(), chat(self.plan), chat(review(self.ids, {"scene_2": decision})),
                                              chat(revised), chat(second)])
                    self.assertEqual(status, "needs_human_review" if remark_left else "accepted")
                    self.assertEqual(self.read("plan_1.json"), revised)
                    self.assertTrue((self.out / "review_1.json").exists())
                    self.assertEqual([(c["stage"], c["iteration"]) for c in self.calls()],
                                     [("plan", 0), ("review", 0), ("revise", 1), ("review", 1)])
                    run_file = self.read("run.json")
                    self.assertEqual((run_file["revisions"], run_file["artifacts"]["final_plan"]), (1, "plan_1.json"))
                    self.assertIn("Было → стало", (self.out / "report.html").read_text(encoding="utf-8"))

    def test_invalid_json_fails_without_retry(self):
        exc, script = self.go([models(), chat("not json")], error=ModelError)
        self.assertEqual(exc.code, "invalid_model_output")
        run_file = self.read("run.json")
        self.assertEqual((run_file["result_status"], run_file["error"]["code"], run_file["error"]["stage"]),
                         ("failed", "invalid_model_output", "plan"))
        call = self.calls()[0]
        self.assertEqual((call["outcome"], call["total_tokens"]), ("invalid_output", 120))
        self.assertIsNone(run_file["artifacts"]["final_plan"])
        self.assertEqual(self.stages()[-1], ("plan", 0, "error"))

    def test_plan_breaking_contract_is_invalid_model_output(self):
        broken = json.loads(json.dumps(self.plan))
        broken["scenes"][0]["source_quote"] = "Цитаты нет в транскрипте"
        exc, _ = self.go([models(), chat(broken)], error=ModelError)
        self.assertEqual(exc.code, "invalid_model_output")
        self.assertFalse((self.out / "plan_0.json").exists())
        self.assertEqual(self.read("status.json")["error_code"], "invalid_model_output")

    def test_timeout_keeps_history_and_unknown_tokens(self):
        timeout = ModelError("Не получен ответ OpenRouter в пределах времени", code="model_timeout")
        exc, _ = self.go([models(), chat(self.plan), chat(timeout)], error=ModelError)
        self.assertEqual(exc.code, "model_timeout")
        self.assertTrue((self.out / "plan_0.json").exists())
        usage = self.read("run.json")["usage"]
        self.assertEqual((usage["attempts_with_usage"], usage["attempts_without_usage"], usage["total_tokens"]), (1, 1, 120))
        self.assertFalse(usage["tokens_complete"])
        self.assertIsNone(self.calls()[-1]["total_tokens"])
        page = (self.out / "report.html").read_text(encoding="utf-8")
        self.assertIn("Место сбоя: <b>Проверяющий оценивает план</b>", page)
        self.assertIn("Не получен ответ OpenRouter", page)

    def test_temporary_error_is_retried_once_inside_budget(self):
        busy = ModelError("OpenRouter HTTP 503: модель или провайдер недоступны", retryable=True)
        status, _ = self.go([models(), chat(self.plan), chat(busy), chat(review(self.ids))])
        self.assertEqual(status, "accepted")
        first, second = self.calls()[1:]
        self.assertEqual((first["call_id"], first["attempt"], first["error_code"]), (second["call_id"], 1, "model_unavailable"))
        self.assertEqual(second["attempt"], 2)
        self.sleep.assert_called_once_with(2.0)
        self.assertEqual(self.read("run.json")["usage"]["retries"], 1)

    def test_attempt_limit_stops_before_http(self):
        exc, script = self.go([models(), chat(self.plan), chat(review(self.ids, {"scene_2": "revise_caption"}))],
                              limits=Limits(max_model_attempts=2), error=RunBudgetExceeded)
        self.assertEqual(len(script.calls), 3)  # на доработку HTTP-запроса не было
        run_file = self.read("run.json")
        self.assertEqual((run_file["error"]["code"], run_file["error"]["stage"]), ("budget_exceeded", "revise"))
        self.assertTrue((self.out / "review_0.json").exists())
        self.assertEqual(self.stages()[-1], ("revise", 1, "error"))

    def test_retry_limit_of_run_is_respected(self):
        busy = ModelError("OpenRouter HTTP 503: модель или провайдер недоступны", retryable=True)
        exc, script = self.go([models(), chat(self.plan), chat(busy)],
                              limits=Limits(max_retries_per_run=0), error=RunBudgetExceeded)
        self.assertEqual(len(script.calls), 3)
        self.sleep.assert_not_called()
        self.assertEqual(self.read("run.json")["error"]["code"], "budget_exceeded")

    def test_shared_deadline_stops_slow_answer(self):
        def slow():
            threading.Event().wait(1.05)  # time.sleep в тесте подменён
            return answer(self.plan)
        exc, _ = self.go([models(), ("/chat/completions", slow)], limits=Limits(execution_timeout_seconds=1),
                         error=RunBudgetExceeded)
        call = self.calls()[0]
        self.assertEqual((call["outcome"], call["error_code"]), ("error", "budget_exceeded"))
        self.assertLessEqual(call["timeout_seconds"], 1)
        self.assertEqual(self.read("run.json")["error"]["code"], "budget_exceeded")

    def test_metrics_write_failure_stops_without_another_request(self):
        original = JsonlMetrics.__call__

        def broken(self, kind, record):
            if kind == "chat":
                raise OSError("/private/path")
            return original(self, kind, record)
        with patch.object(JsonlMetrics, "__call__", broken):
            exc, script = self.go([models(), chat(self.plan)], error=ModelError)
        self.assertEqual(exc.code, "internal_error")
        self.assertEqual(len(script.calls), 2)
        run_file = self.read("run.json")
        self.assertEqual(run_file["error"]["code"], "internal_error")
        self.assertNotIn("/private/path", json.dumps(run_file, ensure_ascii=False))
        self.assertFalse(run_file["usage"]["metrics_complete"])

    def test_stage_metrics_failure_at_finish_is_not_success(self):
        original = JsonlMetrics.__call__

        def broken(self, kind, record):
            if kind == "stage" and record["stage"] == "finish":
                raise OSError("/private/path")
            return original(self, kind, record)
        with patch.object(JsonlMetrics, "__call__", broken):
            exc, _ = self.go([models(), chat(self.plan), chat(review(self.ids))], error=Exception)
        run_file = self.read("run.json")
        self.assertEqual((run_file["result_status"], run_file["error"]["code"]), ("failed", "internal_error"))
        self.assertIsNone(run_file["artifacts"]["final_plan"])
        self.assertFalse(run_file["usage"]["metrics_complete"])
        self.assertEqual(self.read("status.json")["status"], "failed")
        self.assertNotIn("/private/path", json.dumps(run_file, ensure_ascii=False))

    def test_rating_kit_reads_run_file(self):
        from scripts.rating_kit import run_state
        self.go([models(), chat(self.plan), chat(review(self.ids))])
        state = run_state(self.out)
        self.assertEqual((state["run_id"], state["mode"], state["result_status"], state["task"]),
                         ("run-1", "live", "accepted", TASK))
        self.assertEqual(state["catalog_sha256"],
                         json.loads((CATALOG.parent / "source-manifest.json").read_text())["catalog_sha256"])


class DemoContextTests(unittest.TestCase):
    def test_demo_records_stages_without_attempts(self):
        with tempfile.TemporaryDirectory() as d, patch("model_client.request_json") as http:
            out = Path(d) / "demo"
            self.assertEqual(run("Объясни", ROOT / "data/catalog.json", out, True), "demo_accepted")
            http.assert_not_called()
            self.assertFalse((out / "metrics" / "calls.jsonl").exists())
            stages = [r["stage"] for r in read_metrics(out / "metrics", "stage")]
            self.assertEqual(stages, ["input", "plan", "plan_check", "review", "revise", "revision_check", "review", "finish"])
            self.assertEqual(json.loads((out / "run.json").read_text())["mode"], "demo")

    def test_bad_task_is_invalid_input(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "bad"
            with self.assertRaises(Exception):
                run("   ", ROOT / "data/catalog.json", out, True)
            run_file = json.loads((out / "run.json").read_text())
            self.assertEqual((run_file["error"]["code"], run_file["error"]["stage"]), ("invalid_input", "input"))


if __name__ == "__main__":
    unittest.main()
