"""Основные прогоны: набор в папке эксперимента, запуски, пакеты оценщикам, сводка с оценками.

Модели заменены сценарными HTTP-ответами, оценки — заполненными шаблонами пакетов.
"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts import ContractError
from main import digest
from model_client import ModelError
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
        self.plan = {"schema_version": "1.1", "scenes": [
            {"scene_id": f"scene_{n}", "segment_id": sid, "source_start": segments[sid]["start"],
             "source_end": segments[sid]["end"], "caption": f"Caption {n}", "source_quote": segments[sid]["transcript"],
             "selection_reason": "Сценарный выбор"} for n, sid in enumerate(("s4", "s5", "s11"), 1)]}
        self.review = {"schema_version": "1.0", "items": [
            {"scene_id": s["scene_id"], "decision": "accept", "issue": "", "evidence": "", "requested_change": ""}
            for s in self.plan["scenes"]]}
        settings = patch("model_client.settings", return_value=("k", "test:free", 60))
        settings.start()
        self.addCleanup(settings.stop)
        # Модели в run.json берутся из окружения: тест не должен зависеть от локального .env.
        env = patch.dict("os.environ", {
            "TEXT_MODEL_NAME": "test:free", "VISION_MODEL_NAME": "test:free",
            "CUTCRAFT_CODE_REVISION": "test-revision",  # Сценарные запуски из ZIP без .git.
        })
        env.start()
        self.addCleanup(env.stop)

    def run_live(self, responses=None, **options):
        # Второй случай падает на проверке: plan_0 валиден, итогового плана нет — только baseline, пара unavailable.
        responses = responses or [{"data": [MODEL]}, answer(self.plan), answer(self.review), {"data": [MODEL]},
                                  answer(self.plan), answer("not json")]
        with patch("model_client.request_json", side_effect=responses) as http:
            base = experiment.run_experiment(self.bundle, self.root, "exp_test", case_ids=CASES, log=lambda *_: None,
                                             allow_dirty=True, **options)
        self.assertEqual(http.call_count, len(responses))
        return base

    def copy_bundle(self, name):
        target = Path(tempfile.mkdtemp(dir=self.tmp.name)) / name
        shutil.copytree(self.bundle, target)
        return target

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
            experiment.run_experiment(self.bundle, self.root, "exp_test", case_ids=CASES, log=lambda *_: None,
                                      allow_dirty=True)
        meta = json.loads((self.root / "experiment.json").read_text())
        self.assertEqual((meta["dataset_id"], meta["lock_file"], meta["case_ids"], meta["not_run"], meta["stopped"]),
                         ("cutcraft_v1", "docs/evaluation/cutcraft_v1/lock.json", CASES, [], None))
        self.assertEqual(meta["cases_sha256"], digest_file(self.root / "set/cases.json"))
        self.assertEqual(meta["settings"]["mode"], "live")

    def test_resume_with_other_settings_is_refused(self):
        self.run_live()
        with patch("model_client.request_json", side_effect=AssertionError("запрос при других настройках")):
            with self.assertRaisesRegex(ContractError, "settings.limits"):
                experiment.run_experiment(self.bundle, self.root, "exp_test", case_ids=CASES, log=lambda *_: None,
                                          allow_dirty=True, limits=Limits(max_model_attempts=5))
            with self.assertRaisesRegex(ContractError, "experiment_id"):
                experiment.run_experiment(self.bundle, self.root, "exp_other", case_ids=CASES, log=lambda *_: None,
                                          allow_dirty=True)

    def test_live_series_needs_clean_commit(self):
        with patch("main.code_state", return_value=("abc123", True)), \
                patch("model_client.request_json", side_effect=AssertionError("запрос из грязной копии")):
            with self.assertRaisesRegex(ContractError, "незакоммиченные"):
                experiment.run_experiment(self.bundle, self.root, "exp_test", case_ids=CASES, log=lambda *_: None)
        self.assertFalse(self.root.exists())

    def test_systemic_error_stops_series_and_resume_keeps_failure(self):
        quota = ModelError("OpenRouter HTTP 429: дневной лимит бесплатных моделей исчерпан", code="model_unavailable")
        self.run_live([{"data": [MODEL]}, quota])
        runs = json.loads((self.root / "runs.json").read_text())
        self.assertEqual([r["case_id"] for r in runs], CASES[:1])
        meta = json.loads((self.root / "experiment.json").read_text())
        self.assertEqual((meta["stopped"]["code"], meta["stopped"]["case_id"]), ("model_unavailable", CASES[0]))
        self.assertEqual(meta["not_run"], [{"case_id": CASES[1], "repeat": 1}])
        runs_part = experiment.summarize(self.root)["runs"]
        self.assertEqual((runs_part["planned"], runs_part["started"], runs_part["not_started"]),
                         (2, 1, [f"{CASES[1]}/r1"]))
        self.assertIn("Серия остановлена", (self.root / "summary.md").read_text(encoding="utf-8"))
        # Продолжение: упавший запуск остаётся в выборке, выполняется только невыполненное задание.
        self.run_live([{"data": [MODEL]}, answer(self.plan), answer(self.review)])
        statuses = {r["case_id"]: r["result_status"] for r in experiment.summarize(self.root)["run_rows"]}
        self.assertEqual(statuses, {CASES[0]: "failed", CASES[1]: "accepted"})
        self.assertEqual(json.loads((self.root / "experiment.json").read_text())["not_run"], [])

    def test_every_dataset_version_is_checked_against_its_lock(self):
        changed = self.copy_bundle("broken_v1")
        frame = next((changed / "sources/open-culture-voices/frames").iterdir())
        frame.write_bytes(frame.read_bytes() + b"x")
        with self.assertRaisesRegex(ContractError, "отличаются"):
            experiment.run_experiment(changed, self.root, "exp_test", case_ids=CASES[:1], demo=True, log=lambda *_: None)
        # Новая версия с другим dataset_id не проходит без своего lock: проверка не пропускается при смене ID.
        v2 = self.copy_bundle("cutcraft_v2")
        cases = json.loads((v2 / "cases.json").read_text())
        cases["dataset_id"] = "cutcraft_v2"
        (v2 / "cases.json").write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")
        with self.assertRaisesRegex(ContractError, "Нет lock.json набора cutcraft_v2"):
            experiment.run_experiment(v2, self.root, "exp_v2", case_ids=CASES[:1], demo=True, log=lambda *_: None)
        self.assertFalse((self.root / "runs").exists())
        version = Path(tempfile.mkdtemp(dir=self.tmp.name))
        evaluation_set.write_lock(v2, version)
        experiment.run_experiment(v2, self.root, "exp_v2", case_ids=CASES[:1], demo=True, set_dir=version,
                                  log=lambda *_: None)
        self.assertEqual(json.loads((self.root / "experiment.json").read_text())["dataset_id"], "cutcraft_v2")

    def test_kit_ratings_and_summary_link_runs_and_scores(self):
        self.run_live()
        manifest = experiment.build_kit(self.root, ["rater_a", "rater_b"])
        self.assertEqual(sorted(s["variant"] for s in manifest["samples"]), ["baseline", "baseline", "verified"])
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
        self.assertEqual((quality["variants"]["baseline"]["usable"], quality["variants"]["verified"]["usable"]), (2, 1))
        self.assertEqual(quality["variants"]["verified"]["usable_share"], experiment.share(1, 2))
        self.assertEqual(quality["variants"]["verified"]["rated_share"], experiment.share(1, 1))
        for pair in quality["pair_rows"]:
            before, after = pair["baseline_cost"], pair["verified_cost"]
            self.assertEqual((before["chat_attempts"], after["chat_attempts"]), (1, 2))
            self.assertLessEqual(before["duration_ms"], after["duration_ms"])
            self.assertLessEqual(before["known_total_tokens"], after["known_total_tokens"])
        rows = {p["case_id"]: p for p in quality["pair_rows"]}
        self.assertEqual(rows["open-culture-voices_1"]["comparison"], "same_usable")
        # Цепочка case_id → repeat → run_id → план и SHA-256 → sample_id → оценки → согласование.
        first = rows["open-culture-voices_1"]
        plan_file = "runs/open-culture-voices_1__r1/plan_0.json"
        self.assertEqual((first["baseline"]["plan_file"], first["verified"]["plan_file"], first["same_plan"]),
                         (plan_file, plan_file, True))
        self.assertEqual(first["baseline"]["plan_sha256"], digest_file(self.root / plan_file))
        self.assertEqual(set(first["baseline"]["ratings"]), {"rater_a", "rater_b"})
        self.assertEqual((first["baseline"]["final"]["usable"], first["baseline"]["decision_note"]), (True, "Оценки совпали"))
        self.assertEqual(quality["complete_pairs"]["pairs"], 1)
        self.assertEqual((quality["variants"]["baseline"]["samples"], quality["variants"]["verified"]["samples"]), (2, 1))
        second = rows["open-culture-voices_2"]
        self.assertEqual((second["baseline"]["plan_file"], second["verified"]), ("runs/open-culture-voices_2__r1/plan_0.json", None))
        self.assertEqual((rows["open-culture-voices_2"]["comparison"], rows["open-culture-voices_2"]["result_status"]),
                         ("unavailable", "failed"))
        self.assertEqual(rows["open-culture-voices_1"]["run_id"], "exp_test-open-culture-voices_1-r1")
        text = (self.root / "summary.md").read_text(encoding="utf-8")
        self.assertIn("exp_test-open-culture-voices_2-r1", text)
        self.assertIn("invalid_model_output", text)

    def test_kit_is_built_once_and_without_hints(self):
        self.run_live()
        with patch("scripts.rating_kit.sample_html", side_effect=lambda exp, s: f"<p>{s['run_id']}</p>"):
            with self.assertRaisesRegex(ContractError, "подсказки варианта"):
                experiment.build_kit(self.root)
        self.assertFalse((self.root / "manifest.json").exists())
        self.assertFalse((self.root / "packets").exists())
        manifest = experiment.build_kit(self.root)
        before = digest_file(self.root / "manifest.json")
        with self.assertRaisesRegex(ContractError, "новые sample_id не создаются"):
            experiment.build_kit(self.root)
        self.assertEqual(digest_file(self.root / "manifest.json"), before)
        self.assertEqual(sorted(s["variant"] for s in manifest["samples"]), ["baseline", "baseline", "verified"])

    def test_kit_accepts_only_runs_of_this_series(self):
        # Сценарный запуск формы с пометкой live или запуск с другой моделью в оценку не попадает.
        self.run_live()
        path = self.root / "runs/open-culture-voices_1__r1/run.json"
        original = path.read_text(encoding="utf-8")
        data = json.loads(original)
        data["models"] = {"planner": "form-check/scripted:free", "reviewer": "form-check/scripted:free"}
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ContractError, "open-culture-voices_1__r1: не совпадает с experiment.json: models"):
            experiment.build_kit(self.root)
        data = json.loads(original)
        data["run_id"] = "20261217-101932-3bb53d"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ContractError, "не совпадает с experiment.json: run_id"):
            experiment.build_kit(self.root)
        self.assertFalse((self.root / "manifest.json").exists())
        path.write_text(original, encoding="utf-8")
        self.assertEqual(len(experiment.build_kit(self.root)["samples"]), 3)

    def test_demo_runs_do_not_enter_rating(self):
        experiment.run_experiment(self.bundle, self.root, "exp_demo", case_ids=CASES[:1], demo=True, log=lambda *_: None)
        self.assertEqual(json.loads((self.root / "runs/open-culture-voices_1__r1/run.json").read_text())["mode"], "demo")
        with self.assertRaises(ValueError):
            experiment.build_kit(self.root)


if __name__ == "__main__":
    unittest.main()
