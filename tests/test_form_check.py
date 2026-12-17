"""Сценарии scripts/form_check.py дают обещанные ветки остановки через настоящий сервис и API."""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import model_client
from scripts import form_check
from service import API, Config, Server

TASK = "Make a short explaining what Open Culture Voices is and why institutions should share heritage openly."
EXPECTED = {
    "принят": ("accepted", None, None, 2, 0),
    "доработка": ("accepted", None, None, 4, 0),
    "замечание": ("needs_human_review", None, None, 4, 0),
    "без-изменений": ("needs_human_review", None, None, 3, 0),
    "пояснение": ("needs_human_review", None, None, 3, 0),
    "человек": ("needs_human_review", None, None, 2, 0),
    "ошибка-ответа": ("failed", "invalid_model_output", "review", 2, 0),
    "таймаут": ("failed", "model_timeout", "plan", 1, 0),
    "повторы": ("failed", "budget_exceeded", "revise", 5, 2),
}


class FormCheckTests(unittest.TestCase):
    def test_scenarios_reach_their_stop_branches(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        clock = patch.object(model_client, "time", SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: None))
        clock.start()
        self.addCleanup(clock.stop)
        svc, patches = form_check.scripted(Config(runs=Path(tmp.name), scripted=True))
        for p in reversed(patches):
            self.addCleanup(p.stop)
        svc.start()
        server = Server(("127.0.0.1", 0), svc, quiet=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}{API}"

        def call(method, path, body=None):
            data = None if body is None else json.dumps(body).encode()
            request = urllib.request.Request(base + path, data=data, method=method,
                                             headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.loads(response.read())

        for name, (status, code, stage, attempts, retries) in EXPECTED.items():
            with self.subTest(name):
                run_id = call("POST", "/runs", {"source_id": "open-culture-voices",
                                                "task": f"{TASK} сценарий:{name}"})["run_id"]
                for _ in range(200):
                    run = call("GET", f"/runs/{run_id}")
                    if run["state"] == "finished":
                        break
                    threading.Event().wait(0.02)
                error = run["error"] or {}
                self.assertEqual((run["result_status"], error.get("code"), error.get("stage")), (status, code, stage))
                run = svc.public(run_id)
                self.assertEqual((run["usage"]["model_attempts"], run["usage"]["retries"]), (attempts, retries))
                self.assertIsNotNone(run["report_url"])
                record = json.loads((Path(tmp.name) / run_id / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(record["models"], {"planner": form_check.MODEL_ID, "reviewer": form_check.MODEL_ID})
                self.assertEqual((run["mode"], record["mode"]), ("scripted", "scripted"))
                request = json.loads((Path(tmp.name) / run_id / "request.json").read_text(encoding="utf-8"))
                self.assertEqual(request["mode"], "scripted")
                page = (Path(tmp.name) / run_id / "report.html").read_text(encoding="utf-8")
                self.assertIn("СЦЕНАРНЫЕ ОТВЕТЫ", page)
                self.assertNotIn("Живой запуск", page)
                self.assertEqual((Path(tmp.name) / run_id / "plan_1.json").exists(), name in ("доработка", "замечание"))


if __name__ == "__main__":
    unittest.main()
