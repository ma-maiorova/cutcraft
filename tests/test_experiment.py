"""Основные прогоны: набор в папке эксперимента, запуски, пакеты оценщикам, сводка с оценками.

Модели заменены сценарными HTTP-ответами, оценки — заполненными шаблонами пакетов.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from main import digest
from run_context import Limits
from scripts import evaluation_set, experiment
from scripts.rating_kit import Experiment, draft_adjudications, lock_path, merge_ratings
from evaluation import digest_file, write_json

MODEL = {"id": "test:free", "pricing": {"prompt": "0", "completion": "0"},
         "architecture": {"input_modalities": ["text", "image"]}}
USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
CASES = ["open-culture-voices_1", "open-culture-voices_2"]


def answer(value):
    content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {"model": "actual:free", "choices": [{"message": {"content": content}}], "usage": USAGE}


class ExperimentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.bundle = Path(cls.tmp.name) / "cutcraft_v1"
        evaluation_set.build(cls.bundle)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=self.tmp.name)) / "exp"
        catalog = json.loads((self.bundle / "sources/open-culture-voices/catalog.json").read_text())
        segments = {s["segment_id"]: s for s in catalog["segments"]}
        self.plan = {"schema_version": "1.0", "scenes": [
            {"scene_id": f"scene_{n}", "segment_id": sid, "source_start": segments[sid]["start"],
             "source_end": segments[sid]["end"], "caption": f"Caption {n}", "source_quote": segments[sid]["transcript"],
             "selection_reason": "Сценарный выбор"} for n, sid in enumerate(("s4", "s5", "s10"), 1)]}
        self.review = {"schema_version": "1.0", "items": [
            {"scene_id": s["scene_id"], "decision": "accept", "issue": "", "evidence": "", "requested_change": ""}
            for s in self.plan["scenes"]]}
        settings = patch("model_client.settings", return_value=("k", "test:free", 60))
        settings.start()
        self.addCleanup(settings.stop)

    def run_live(self):
        responses = [{"data": [MODEL]}, answer(self.plan), answer(self.review), {"data": [MODEL]}, answer("not json")]
        # Модели в run.json берутся из окружения: тест не должен зависеть от локального .env.
        env = patch.dict("os.environ", {"TEXT_MODEL_NAME": "test:free", "VISION_MODEL_NAME": "test:free"})
        env.start()
        self.addCleanup(env.stop)
        with patch("model_client.request_json", side_effect=responses) as http:
            base = experiment.run_experiment(self.bundle, self.root, "exp_test", case_ids=CASES, log=lambda *_: None)
        self.assertEqual(http.call_count, 5)
        return base

    def test_runs_are_saved_with_settings_and_resume(self):
        base = self.run_live()
        runs = json.loads((self.root / "runs.json").read_text())
        self.assertEqual(runs, [{"case_id": c, "repeat": 1, "run_dir": f"runs/{c}__r1"} for c in CASES])
        self.assertEqual((base["limits"], base["repeats_per_case"], base["rater_ids"]),
                         (Limits().as_dict(), 1, ["rater_1", "rater_2"]))
        self.assertEqual(base["planner_prompt_sha256"], digest(Path(experiment.__file__).parents[1] / "prompts/planner.txt"))
        first = json.loads((self.root / "runs/open-culture-voices_1__r1/run.json").read_text())
        cases = json.loads((self.root / "set/cases.json").read_text())
        self.assertEqual(first["catalog_sha256"], cases["cases"][0]["catalog_sha256"])
        self.assertEqual((first["run_id"], first["result_status"]), ("exp_test-open-culture-voices_1-r1", "accepted"))
        evaluation_set.verify(self.root / "set")  # копия набора внутри эксперимента совпадает с lock
        with patch("model_client.request_json", side_effect=AssertionError("повторный запрос")):
            experiment.run_experiment(self.bundle, self.root, "exp_test", case_ids=CASES, log=lambda *_: None)

    def test_kit_ratings_and_summary_link_runs_and_scores(self):
        self.run_live()
        manifest = experiment.build_kit(self.root, ["rater_a", "rater_b"])
        self.assertEqual(sorted(s["variant"] for s in manifest["samples"]), ["baseline", "verified"])
        self.assertTrue((self.root / "packets/rater_a/index.html").is_file())
        page = (self.root / "packets/rater_a/index.html").read_text(encoding="utf-8")
        self.assertNotIn("exp_test-open-culture-voices_1-r1", page)  # оценщик не видит запуск и вариант
        self.assertNotIn("verified", page)
        self.assertIn("data:image/", page)  # кадры источника из set/sources встроены в пакет
        files = []
        for rater in ("rater_a", "rater_b"):
            path = self.root / "packets" / rater / "ratings.json"
            doc = json.loads(path.read_text())
            for item in doc["ratings"]:
                item.update(faithfulness=2, relevance=2, coherence=2, critical_distortion=False)
            path.write_text(json.dumps(doc), encoding="utf-8")
            files.append(path)
        ratings_path = self.root / "ratings.json"
        write_json(ratings_path, merge_ratings(manifest, files))
        lock_path(ratings_path).write_text(f"{digest_file(ratings_path)}  ratings.json\n", encoding="utf-8")
        exp = Experiment(self.root, manifest)
        adjudications, conflicts = draft_adjudications(json.loads(ratings_path.read_text()), manifest,
                                                       plan_valid=exp.plan_valid)
        self.assertEqual(conflicts, [])
        write_json(self.root / "adjudications.json", adjudications)
        summary = experiment.summarize(self.root, ratings_path, self.root / "adjudications.json")
        runs = summary["runs"]
        self.assertEqual((runs["runs"], runs["by_status"], runs["failed_by_code"]),
                         (2, {"accepted": 1, "failed": 1}, {"invalid_model_output": 1}))
        quality = summary["quality"]
        self.assertEqual((quality["variants"]["baseline"]["usable"], quality["variants"]["verified"]["usable"]), (1, 1))
        rows = {p["case_id"]: p for p in quality["pair_rows"]}
        self.assertEqual(rows["open-culture-voices_1"]["comparison"], "same_usable")
        self.assertEqual((rows["open-culture-voices_2"]["comparison"], rows["open-culture-voices_2"]["result_status"]),
                         ("unavailable", "failed"))
        self.assertEqual(rows["open-culture-voices_1"]["run_id"], "exp_test-open-culture-voices_1-r1")
        text = (self.root / "summary.md").read_text(encoding="utf-8")
        self.assertIn("exp_test-open-culture-voices_2-r1", text)
        self.assertIn("invalid_model_output", text)

    def test_demo_runs_do_not_enter_rating(self):
        experiment.run_experiment(self.bundle, self.root, "exp_demo", case_ids=CASES[:1], demo=True, log=lambda *_: None)
        self.assertEqual(json.loads((self.root / "runs/open-culture-voices_1__r1/run.json").read_text())["mode"], "demo")
        with self.assertRaises(ValueError):
            experiment.build_kit(self.root)


if __name__ == "__main__":
    unittest.main()
