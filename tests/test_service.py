"""Сервис по HTTP на свободном локальном порту: форма, /api/v1, очередь, доступ, ошибки, восстановление.

Живой режим проверяется на сценарных ответах модели: сеть не используется.
"""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from model_client import ModelError
from run_context import read_metrics
from service import API, Config, Server, Service

SOURCE = "open-culture-voices"
TASK = "Make a short explaining what Open Culture Voices is and why institutions should share heritage openly."
MODEL = {"id": "test:free", "pricing": {"prompt": "0", "completion": "0"},
         "architecture": {"input_modalities": ["text", "image"]}}
USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


def answer(value):
    return {"model": "actual:free", "choices": [{"message": {"content": json.dumps(value, ensure_ascii=False)}}],
            "usage": USAGE}


class ServiceTests(unittest.TestCase):
    def start(self, **options):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runs = Path(tmp.name) / "runs"
        options.setdefault("demo", True)
        self.service = Service(Config(runs=self.runs, **options))
        self.service.start()
        self.server = Server(("127.0.0.1", 0), self.service, quiet=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        sleep = patch("service.time.sleep")  # задержка после неверного кода не нужна в тестах
        sleep.start()
        self.addCleanup(sleep.stop)

    def call(self, method, path, body=None, *, headers=None, raw=None, content_type="application/json"):
        data = raw if raw is not None else None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers or {})
        if data is not None and content_type:
            request.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers, error.read()

    def json(self, method, path, body=None, **kwargs):
        status, headers, data = self.call(method, path, body, **kwargs)
        return status, headers, json.loads(data) if data else None

    def wait(self, run_id, headers=None):
        for _ in range(200):
            status, _, data = self.json("GET", f"{API}/runs/{run_id}", headers=headers)
            self.assertEqual(status, 200)
            if data["run"]["state"] == "finished":
                return data["run"]
            time.sleep(0.05)
        self.fail("Запуск не завершился")

    def test_form_and_health(self):
        self.start()
        status, headers, page = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertIn(b'<script src="/app.js"', page)
        self.assertEqual(self.call("GET", "/app.js")[0], 200)
        status, _, health = self.json("GET", f"{API}/health")
        self.assertEqual((health["mode"], health["ready"], health["auth_required"]), ("demo", True, False))
        self.assertEqual(health["limits"]["max_model_attempts"], 6)
        self.assertEqual((health["queue_limit"], health["workers"], health["daily_live_runs"], health["live_runs_today"]),
                         (5, 1, 20, 0))

    def test_demo_run_from_form_to_report(self):
        self.start()
        status, _, data = self.json("GET", f"{API}/sources")
        self.assertEqual(status, 200)
        self.assertEqual({s["source_id"] for s in data["sources"]}, {SOURCE, "wikimania-free-knowledge"})
        text = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("catalog", text)  # пути и manifest остаются на сервере
        self.assertNotIn(str(Path.home()), text)
        status, headers, created = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK})
        self.assertEqual(status, 202)
        run_id = created["run"]["run_id"]
        self.assertEqual(headers["Location"], f"{API}/runs/{run_id}")
        self.assertIn(created["run"]["state"], ("queued", "running", "finished"))
        run = self.wait(run_id)
        self.assertEqual((run["result_status"], run["mode"], run["revisions"]), ("demo_accepted", "demo", 1))
        self.assertEqual(run["report_url"], f"{API}/runs/{run_id}/report")
        status, headers, page = self.call("GET", run["report_url"])
        self.assertEqual(status, 200)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        page = page.decode("utf-8")
        for text in ("Было → стало", "Метрики запуска", 'src="data:image/jpeg;base64,', run_id):
            self.assertIn(text, page)
        status, _, listing = self.json("GET", f"{API}/runs")
        self.assertEqual([r["run_id"] for r in listing["runs"]], [run_id])

    def test_access_code_header_and_session_cookie(self):
        self.start(access_code="test-code-123")
        status, _, data = self.json("GET", f"{API}/sources")
        self.assertEqual((status, data["error"]["code"]), (401, "unauthorized"))
        self.assertEqual(self.call("GET", f"{API}/sources", headers={"X-Access-Code": "test-code-123"})[0], 200)
        self.assertEqual(self.json("POST", f"{API}/session", {"access_code": "wrong"})[0], 401)
        status, headers, _ = self.call("POST", f"{API}/session", {"access_code": "test-code-123"})
        self.assertEqual(status, 204)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertNotIn("test-code-123", cookie)
        session = {"Cookie": cookie.split(";")[0]}
        status, _, created = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK}, headers=session)
        self.assertEqual(status, 202)
        run = self.wait(created["run"]["run_id"], headers=session)
        self.assertEqual(self.call("GET", run["report_url"])[0], 401)
        self.assertEqual(self.call("GET", run["report_url"], headers=session)[0], 200)
        self.assertTrue(self.json("GET", f"{API}/health")[2]["auth_required"])

    def test_errors_have_one_format(self):
        self.start()
        cases = [
            (("POST", f"{API}/runs", {"source_id": "nope", "task": TASK}), 404, "source_not_found"),
            (("POST", f"{API}/runs", {"source_id": SOURCE, "task": "  "}), 400, "invalid_request"),
            (("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK, "extra": 1}), 400, "invalid_request"),
            (("POST", f"{API}/runs", None), 415, "unsupported_media_type"),
            (("GET", f"{API}/runs/nope"), 404, "run_not_found"),
            (("GET", f"{API}/runs/..%2F..%2Fetc"), 404, "run_not_found"),
            (("GET", f"{API}/nothing"), 404, "not_found"),
        ]
        for args, code, error in cases:
            status, _, data = self.json(*args)
            self.assertEqual((status, data["error"]["code"]), (code, error), args)
            self.assertTrue(data["error"]["message"])
        status, _, data = self.json("POST", f"{API}/runs", raw=b"{not json")
        self.assertEqual((status, data["error"]["code"]), (400, "invalid_request"))
        status, _, data = self.json("POST", f"{API}/runs", raw=b"x" * 20000)
        self.assertEqual((status, data["error"]["code"]), (413, "payload_too_large"))
        status, headers, data = self.json("DELETE", f"{API}/runs")
        self.assertEqual((status, headers["Allow"], data["error"]["code"]), (405, "GET, POST", "method_not_allowed"))
        status, _, data = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK}, content_type="text/plain")
        self.assertEqual(status, 415)

    def test_queue_and_daily_limits(self):
        self.start(queue_limit=0)
        status, headers, data = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK})
        self.assertEqual((status, data["error"]["code"], headers["Retry-After"]), (429, "queue_full", "60"))
        with patch("service.settings", return_value=("k", "m:free", 60)):
            self.start(demo=False, daily_live_runs=0)
        status, _, data = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK})
        self.assertEqual((status, data["error"]["code"]), (429, "daily_limit"))

    def test_one_active_five_waiting_and_daily_limit_survives_restart(self):
        # Как на стенде: один запуск выполняется, пять ждут, шестой ожидающий получает queue_full.
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_run(task, catalog, run_dir, demo, **kwargs):
            release.wait(10)
            record = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
            record.update(state="finished", result_status="accepted")
            (run_dir / "run.json").write_text(json.dumps(record), encoding="utf-8")
            return "accepted"
        with patch("service.settings", return_value=("k", "m:free", 60)), \
                patch("service.orchestrator.run", side_effect=slow_run):
            self.start(demo=False, daily_live_runs=7)
            created = []
            for n in range(6):
                status, headers, data = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": f"{TASK} {n}"})
                self.assertEqual(status, 202)
                created.append(data["run"]["run_id"])
                if n == 0:
                    for _ in range(100):  # первый запуск забирает фоновый поток
                        if self.json("GET", f"{API}/runs/{created[0]}")[2]["run"]["queue_position"] is None:
                            break
                        time.sleep(0.02)
            positions = [self.json("GET", f"{API}/runs/{run_id}")[2]["run"]["queue_position"] for run_id in created]
            self.assertEqual(positions, [None, 1, 2, 3, 4, 5])
            status, headers, data = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK})
            self.assertEqual((status, data["error"]["code"], headers["Retry-After"]), (429, "queue_full", "60"))
            health = self.json("GET", f"{API}/health")[2]
            self.assertEqual((health["queue"], health["queue_limit"], health["workers"], health["live_runs_today"]),
                             (5, 5, 1, 6))
            release.set()
            for run_id in created:
                self.wait(run_id)
            status, _, data = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK})
            self.assertEqual(status, 202)  # седьмой живой запуск за сутки
            self.wait(data["run"]["run_id"])
            status, _, data = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK})
            self.assertEqual((status, data["error"]["code"]), (429, "daily_limit"))
            health = self.json("GET", f"{API}/health")[2]
            self.assertEqual((health["live_runs_today"], health["daily_live_runs"]), (7, 7))
            # Перезапуск сервиса не обнуляет дневной лимит: он считается по request.json.
            restarted = Service(Config(demo=False, runs=self.runs, daily_live_runs=7))
            self.assertEqual(restarted.live_runs_today(), 7)

    def test_live_mode_without_key_is_reported(self):
        with patch("service.settings", side_effect=ModelError("Заполни OPENROUTER_API_KEY в локальном .env")):
            self.start(demo=False)
        health = self.json("GET", f"{API}/health")[2]
        self.assertFalse(health["ready"])
        self.assertIn("OPENROUTER_API_KEY", health["problem"])
        status, _, data = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK})
        self.assertEqual((status, data["error"]["code"]), (503, "service_unavailable"))

    def test_restart_closes_unfinished_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            stale = Path(tmp) / "runs" / "20261217-010101-abcdef"
            stale.mkdir(parents=True)
            (stale / "run.json").write_text(json.dumps({"run_id": stale.name, "state": "running",
                                                        "current_stage": "review"}), encoding="utf-8")
            Service(Config(demo=True, runs=Path(tmp) / "runs"))
            data = json.loads((stale / "run.json").read_text(encoding="utf-8"))
        self.assertEqual((data["state"], data["result_status"], data["error"]["stage"]), ("finished", "failed", "review"))
        self.assertIn("перезапущен", data["error"]["message"])

    def test_live_run_through_api_records_metrics(self):
        catalog = json.loads((Path(__file__).resolve().parents[1] / f"data/sources/{SOURCE}/catalog.json").read_text())
        segments = {s["segment_id"]: s for s in catalog["segments"]}
        plan = {"schema_version": "1.0", "scenes": [
            {"scene_id": f"scene_{n}", "segment_id": sid, "source_start": segments[sid]["start"],
             "source_end": segments[sid]["end"], "caption": f"Caption {n}", "source_quote": segments[sid]["transcript"],
             "selection_reason": "Сценарный выбор"} for n, sid in enumerate(("s4", "s5", "s10"), 1)]}
        review = {"schema_version": "1.0", "items": [
            {"scene_id": s["scene_id"], "decision": "accept", "issue": "", "evidence": "", "requested_change": ""}
            for s in plan["scenes"]]}
        with patch("service.settings", return_value=("k", "test:free", 60)), \
             patch("model_client.settings", return_value=("k", "test:free", 60)), \
             patch("model_client.request_json", side_effect=[{"data": [MODEL]}, answer(plan), answer(review)]):
            self.start(demo=False)
            status, _, created = self.json("POST", f"{API}/runs", {"source_id": SOURCE, "task": TASK})
            self.assertEqual(status, 202)
            run = self.wait(created["run"]["run_id"])
        self.assertEqual((run["result_status"], run["mode"]), ("accepted", "live"))
        self.assertEqual((run["usage"]["model_attempts"], run["usage"]["total_tokens"]), (2, 30))
        calls = read_metrics(self.runs / run["run_id"] / "metrics", "chat")
        self.assertEqual([c["stage"] for c in calls], ["plan", "review"])
        request = json.loads((self.runs / run["run_id"] / "request.json").read_text())
        self.assertEqual(request["mode"], "live")


class StartupTests(unittest.TestCase):
    def test_open_host_requires_access_code(self):
        from service import main
        with patch.dict("os.environ", {"CUTCRAFT_ACCESS_CODE": ""}), patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                main(["--demo", "--host", "0.0.0.0", "--port", "0"])


if __name__ == "__main__":
    unittest.main()
