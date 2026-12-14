import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from model_client import ModelError, chat_json
from main import resolve_frames
from planner import build_plan, revise_plan
from reviewer import review_plan
from runtime_protocols import AttemptTicket, RunBudgetExceeded

ROOT = Path(__file__).resolve().parents[1]
MODEL = {"id": "test:free", "pricing": {"prompt": "0", "completion": "0"},
         "architecture": {"input_modalities": ["text", "image"]}}
METADATA = {"data": [MODEL]}
COMPLETION = {"model": "actual:free", "choices": [{"message": {"content": '{"ok": true}'}}],
              "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                        "completion_tokens_details": {"reasoning_tokens": 2}}}


class RecordingRun:
    """Двойник контекста Кирилла. Контролирует границу HTTP и сохраняет записи."""
    run_id = "run_test"

    def __init__(self):
        self.open = []
        self.finished = []
        self.remaining = 5
        self.chat_slots = 6
        self.stage = "plan"
        self.iteration = 0

    def remaining_seconds(self):
        return self.remaining

    def begin_attempt(self, kind, call_id, attempt, requested_timeout_seconds):
        if self.remaining <= 0 or kind == "chat" and self.chat_slots == 0:
            raise RunBudgetExceeded("бюджет")
        if kind == "chat":
            self.chat_slots -= 1
        ticket = AttemptTicket(f"req_{len(self.finished)}", call_id, self.stage, self.iteration,
                               kind, attempt, min(self.remaining, requested_timeout_seconds))
        self.open.append(ticket)
        return ticket

    def finish_attempt(self, ticket, record):
        self.open.remove(ticket)
        self.finished.append((ticket, record))

    def retry_delay(self, call_id, attempt, retry_after_seconds):
        return retry_after_seconds if retry_after_seconds is not None else 1


class RuntimeClientTests(unittest.TestCase):
    def setUp(self):
        self.run_context = RecordingRun()
        settings = patch("model_client.settings", return_value=("example", "test:free", 10))
        settings.start()
        self.addCleanup(settings.stop)

    def invoke(self, **kwargs):
        return chat_json("system", {"task": "test"}, runtime=self.run_context, **kwargs)

    def test_both_roles_share_metadata_and_record_usage_with_capped_timeout(self):
        def answer(path, key, timeout, body=None, *, on_status):
            self.assertEqual(timeout, 5)
            on_status(200)
            return METADATA if path == "/models" else COMPLETION

        with patch("model_client.request_json", side_effect=answer) as http:
            self.assertEqual(self.invoke(), {"ok": True})
            self.run_context.stage = "review"
            self.assertEqual(self.invoke(vision=True, model_env="VISION_MODEL_NAME"), {"ok": True})
        metadata, plan, review = [record for _, record in self.run_context.finished]
        self.assertEqual(http.call_count, 3)
        self.assertEqual(metadata["http_status"], 200)
        self.assertEqual([plan["stage"], review["stage"]], ["plan", "review"])
        self.assertEqual(review["actual_model"], "actual:free")
        self.assertEqual((review["total_tokens"], review["reasoning_tokens"]), (15, 2))
        self.assertTrue(review["usage_available"])
        self.assertFalse(self.run_context.open)

    def test_planner_reviewer_and_revision_use_one_context(self):
        catalog_path = ROOT / "data/catalog.json"
        catalog = json.loads(catalog_path.read_text())
        plan = build_plan("test", catalog, demo=True)
        changed = plan["scenes"][1]
        review = {"schema_version": "1.0", "items": [
            {"scene_id": scene["scene_id"], "decision": "accept",
             "issue": "", "evidence": "", "requested_change": ""} for scene in plan["scenes"]
        ]}
        review["items"][1].update(decision="revise_caption", issue="Не подтверждено",
                                  evidence=changed["source_quote"], requested_change="Сверить с цитатой")
        revised = copy.deepcopy(plan)
        revised["scenes"][1]["caption"] = "Исправленная подпись по цитате"
        frames = resolve_frames(catalog, catalog_path.parent)

        def answer(value):
            return {**COMPLETION, "choices": [{"message": {"content": json.dumps(value)}}]}

        with patch("model_client.request_json", side_effect=[
            METADATA, answer(plan), answer(review), answer(revised)
        ]) as http:
            initial = build_plan("test", catalog, runtime=self.run_context)
            self.run_context.stage = "review"
            remarks = review_plan("test", catalog, initial, frames, runtime=self.run_context)
            self.run_context.stage, self.run_context.iteration = "revise", 1
            final = revise_plan("test", catalog, initial, remarks, runtime=self.run_context)
        self.assertEqual(final, revised)
        request = json.loads(http.call_args_list[2].args[3])
        self.assertTrue(any(part["type"] == "image_url" for part in request["messages"][1]["content"]))
        self.assertEqual(http.call_count, 4)
        self.assertEqual([record["stage"] for _, record in self.run_context.finished[1:]],
                         ["plan", "review", "revise"])

    def test_temporary_error_retries_once_with_same_call_id(self):
        error = ModelError("temporary", retryable=True, retry_after_seconds=2)
        with patch("model_client.request_json", side_effect=[METADATA, error, COMPLETION]), \
             patch("model_client.time.sleep") as sleep:
            self.assertEqual(self.invoke(), {"ok": True})
        first, second = [record for _, record in self.run_context.finished[1:]]
        self.assertEqual(first["call_id"], second["call_id"])
        self.assertEqual([first["attempt"], second["attempt"]], [1, 2])
        self.assertIsNone(first["total_tokens"])
        sleep.assert_called_once_with(2)

    def test_retry_cannot_cross_deadline(self):
        error = ModelError("temporary", retryable=True, retry_after_seconds=5)
        with patch("model_client.request_json", side_effect=[METADATA, error]) as http, \
             patch("model_client.time.sleep") as sleep:
            with self.assertRaises(RunBudgetExceeded):
                self.invoke()
        self.assertEqual(http.call_count, 2)
        self.assertFalse(self.run_context.open)
        sleep.assert_not_called()

    def test_no_chat_http_when_budget_refuses_reservation(self):
        self.run_context.chat_slots = 0
        with patch("model_client.request_json", return_value=METADATA) as http:
            with self.assertRaises(RunBudgetExceeded):
                self.invoke()
        self.assertEqual(http.call_count, 1)
        self.assertEqual(len(self.run_context.finished), 1)

    def test_timeout_unknown_usage_is_recorded_without_retry(self):
        with patch("model_client.request_json",
                   side_effect=[METADATA, ModelError("timeout", code="model_timeout")]) as http:
            with self.assertRaises(ModelError) as caught:
                self.invoke()
        self.assertEqual(caught.exception.code, "model_timeout")
        self.assertEqual(http.call_count, 2)
        call = self.run_context.finished[-1][1]
        self.assertEqual(call["error_code"], "model_timeout")
        self.assertIsNone(call["total_tokens"])
        self.assertFalse(call["usage_available"])

    def test_invalid_json_keeps_usage_without_retry(self):
        invalid = copy.deepcopy(COMPLETION)
        invalid["choices"][0]["message"]["content"] = "not json"
        with patch("model_client.request_json", side_effect=[METADATA, invalid]) as http:
            with self.assertRaises(ModelError) as caught:
                self.invoke()
        self.assertEqual(caught.exception.code, "invalid_model_output")
        self.assertEqual(http.call_count, 2)
        call = self.run_context.finished[-1][1]
        self.assertEqual((call["outcome"], call["total_tokens"]), ("invalid_output", 15))

    def test_metrics_callback_failure_stops_without_another_request(self):
        with patch("model_client.request_json", return_value=METADATA) as http, \
             patch.object(self.run_context, "finish_attempt", side_effect=OSError("private path")):
            with self.assertRaises(ModelError) as caught:
                self.invoke()
        self.assertEqual(caught.exception.code, "internal_error")
        self.assertNotIn("private path", str(caught.exception))
        self.assertEqual(http.call_count, 1)


class PlannerRevisionTests(unittest.TestCase):
    def test_caption_revision_passes_runtime_and_preserves_accepted_scenes(self):
        catalog, plan, review = [json.loads((ROOT / "examples" / f"{name}.json").read_text())
                                 for name in ("catalog", "plan", "review")]
        revised = copy.deepcopy(plan)
        revised["scenes"][1]["caption"] = "Метод проверили только на симуляции"
        runtime = RecordingRun()
        with patch("planner.chat_json", return_value=revised) as model:
            self.assertEqual(revise_plan("test", catalog, plan, review, runtime=runtime), revised)
            self.assertIs(model.call_args.kwargs["runtime"], runtime)
        wrong_fields = copy.deepcopy(revised)
        wrong_fields["scenes"][1]["source_start"] += 0.1
        reordered = copy.deepcopy(revised)
        reordered["scenes"].reverse()
        for bad in (wrong_fields, reordered):
            with patch("planner.chat_json", return_value=bad):
                with self.assertRaises(ModelError) as caught:
                    revise_plan("test", catalog, plan, review, runtime=runtime)
            self.assertEqual(caught.exception.code, "invalid_model_output")

    def test_demo_with_runtime_makes_no_http_attempts(self):
        catalog = json.loads((ROOT / "examples/catalog.json").read_text())
        context = RecordingRun()
        with patch("model_client.request_json") as http:
            self.assertEqual(len(build_plan("test", catalog, demo=True, runtime=context)["scenes"]), 3)
        http.assert_not_called()
        self.assertFalse(context.finished)
