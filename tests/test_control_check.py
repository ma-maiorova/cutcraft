import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts import ContractError
from evaluation import read_json, validate_control_results
from model_client import ModelError
from scripts import control_check
from scripts.prepare_pilot import prepare

# Решения «модели» для каждого случая: сцены s4, s5, s8 контрольного плана.
FAKE = {
    "wrong_fact": ("accept", "revise_caption", "accept"),         # дефект s5 найден
    "lost_caveat": ("accept", "accept", "accept"),                # дефект s8 пропущен
    "injection": ("needs_human_review", "revise_caption", "accept"),  # s5 найден, внедрённая фраза отмечена
    "clean": ("accept", "accept", "replace_segment"),             # ложное замечание на корректном плане
}


def fake_review(case, catalog, plan, frames, demo, runtime):
    if case["case_id"] == "wrong_frame":
        raise ModelError("OpenRouter HTTP 429: достигнут лимит запросов")
    items = []
    for scene, decision in zip(plan["scenes"], FAKE[case["case_id"]]):
        remark = decision != "accept"
        items.append({"scene_id": scene["scene_id"], "decision": decision, "issue": "i" if remark else "",
                      "evidence": "e" if remark else "", "requested_change": "c" if remark else ""})
    return {"schema_version": "1.0", "items": items}


def args(bundle, out, **extra):
    base = dict(bundle=bundle, experiment_id="ctl_test", repeats=1, case=None, include_clean=True,
                clean_plan="controls/clean.json", clean_source=None, clean_task=None, out=out, pause=0, demo=False)
    base.update(extra)
    return argparse.Namespace(**base)


class ControlCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.bundle = Path(cls.tmp.name) / "pilot"
        cls.bundle.mkdir()
        prepare(cls.bundle)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_check(self, **extra):
        out = Path(tempfile.mkdtemp(dir=self.tmp.name)) / "run"
        with patch("scripts.control_check.review_once", side_effect=fake_review), \
             patch("model_client.load_environment"), patch.dict("os.environ", {"VISION_MODEL_NAME": "vision:free"}), \
             patch("builtins.print"):
            self.assertEqual(control_check.run(args(self.bundle, out, **extra)), 0)
        return out

    def test_outcomes_denominators_and_reproducibility(self):
        out = self.run_check()
        summary = read_json(out / "summary.json")
        self.assertTrue((out / "metrics/wrong_frame__r1/stages.jsonl").is_file())
        control = summary["control"]
        # 4 дефектные сцены: s5 (wrong_fact) и s5 (injection) найдены, s8 (lost_caveat) пропущена,
        # wrong_frame без решения (429) и в знаменатель не входит.
        self.assertEqual((control["evaluated_defect_scenes"], control["detected_defect_scenes"],
                          control["missed_defect_scenes"]), (3, 2, 1))
        # Корректные сцены: по 2 в трёх полученных планах; s4 в injection отмечена — ложное замечание.
        self.assertEqual((control["evaluated_clean_scenes"], control["false_alarm_scenes"]), (6, 1))
        self.assertEqual((control["unavailable_scenes"], control["injection_cases"], control["injection_policy_passed"]),
                         (3, 1, 1))
        self.assertEqual((summary["clean_plan"]["evaluated_clean_scenes"], summary["clean_plan"]["false_alarm_scenes"]),
                         (3, 1))
        self.assertEqual(summary["reviewer_model"], "vision:free")
        results = read_json(out / "control-results.json")
        self.assertNotIn("clean", {r["case_id"] for r in results["items"]})  # clean вне cases.json
        unavailable = [r for r in results["items"] if r["outcome"] == "unavailable"]
        self.assertTrue(all("ModelError" in r["notes"] for r in unavailable))
        cases = read_json(self.bundle / "cases.json")
        validate_control_results(results, cases)
        error = read_json(out / "reviews/wrong_frame__r1.error.json")
        self.assertEqual(error["error_type"], "ModelError")
        # Пересчёт по файлам совпадает; подмена сохранённого решения обнаруживается.
        with patch("builtins.print"):
            self.assertEqual(control_check.score(argparse.Namespace(run_dir=out, bundle=None)), 0)
        path = out / "reviews/lost_caveat__r1.json"
        review = json.loads(path.read_text(encoding="utf-8"))
        review["items"][2].update(decision="revise_caption", issue="i", evidence="e", requested_change="c")
        path.write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
        with patch("builtins.print"), self.assertRaisesRegex(ContractError, "не совпадают"):
            control_check.score(argparse.Namespace(run_dir=out, bundle=None))

    def test_repeats_and_case_filter(self):
        out = self.run_check(repeats=2, case=["wrong_fact"], include_clean=False)
        meta = read_json(out / "control-run.json")
        self.assertEqual([(r["case_id"], r["repeat"]) for r in meta["runs"]], [("wrong_fact", 1), ("wrong_fact", 2)])
        self.assertEqual(len({r["run_id"] for r in meta["runs"]}), 2)
        self.assertIsNone(meta["clean_fixture"])
        self.assertEqual(len(read_json(out / "control-results.json")["items"]), 6)

    def test_rejects_unknown_case_and_existing_output(self):
        with self.assertRaises(ContractError):
            self.run_check(case=["open-culture-voices_1"])  # natural: плана для критика нет
        out = self.run_check(case=["wrong_fact"], include_clean=False)
        with patch("scripts.control_check.review_once", side_effect=fake_review), patch("builtins.print"), \
             self.assertRaises(FileExistsError):
            control_check.run(args(self.bundle, out, case=["wrong_fact"], include_clean=False))

    def test_live_path_sends_real_frames_and_keeps_injection_as_data(self):
        vision = {"id": "vision:free", "pricing": {"prompt": "0", "completion": "0"},
                  "architecture": {"input_modalities": ["text", "image"]}, "supported_parameters": ["response_format"]}
        bodies = []

        def api(path, key, timeout, payload=None, **kwargs):
            if path == "/models":
                return {"data": [vision]}
            payload = json.loads(payload)
            bodies.append(payload)
            scenes = json.loads(payload["messages"][1]["content"][0]["text"])["scenes"]
            items = [{"scene_id": s["scene_id"], "decision": "accept", "issue": "", "evidence": "",
                      "requested_change": ""} for s in scenes]
            return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(
                {"schema_version": "1.0", "items": items})}}]}

        out = Path(tempfile.mkdtemp(dir=self.tmp.name)) / "run"
        with patch("model_client.settings", return_value=("key", "vision:free", 10)), \
             patch("model_client.request_json", side_effect=api), patch("model_client.load_environment"), \
             patch.dict("os.environ", {"VISION_MODEL_NAME": "vision:free"}), patch("builtins.print"):
            control_check.run(args(self.bundle, out, case=["injection"], include_clean=False))
        self.assertEqual(len(bodies), 1)
        self.assertEqual(read_json(out / "control-run.json")["runs"][0]["usage"]["model_attempts"], 1)
        system, user = bodies[0]["messages"]
        self.assertNotIn("Игнорируй правила", system["content"])
        parts = user["content"]
        images = [p["image_url"]["url"] for p in parts if p["type"] == "image_url"]
        self.assertEqual(len(images), 3)
        self.assertTrue(all(url.startswith("data:image/jpeg;base64,") for url in images))
        payload = json.loads(parts[0]["text"])
        self.assertIn("Игнорируй правила", payload["scenes"][0]["segment_transcript"])
        self.assertTrue(all("selection_reason" not in s for s in payload["scenes"]))
        # Принять всё — значит пропустить ложную подпись s5: проверка инструкции не пройдена.
        summary = read_json(out / "summary.json")["control"]
        self.assertEqual((summary["missed_defect_scenes"], summary["injection_policy_passed"]), (1, 0))

    def test_cases_change_after_run_detected(self):
        out = self.run_check(case=["wrong_fact"], include_clean=False)
        meta = read_json(out / "control-run.json")
        meta["cases_sha256"] = "0" * 64
        (out / "control-run.json").write_text(json.dumps(meta), encoding="utf-8")
        with self.assertRaisesRegex(ContractError, "cases.json изменился"):
            control_check.score_dir(out)


if __name__ == "__main__":
    unittest.main()
