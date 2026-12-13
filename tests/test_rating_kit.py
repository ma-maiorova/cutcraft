import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from contracts import ContractError
from evaluation import AGREED_NOTE, read_json, validate_adjudications, validate_ratings, write_json
from main import run
from scripts import rating_kit
from scripts.prepare_pilot import prepare

SECRET = "SECRET_SELECTION_REASON"


def make_plan(catalog, ids, caption=None):
    segments = {s["segment_id"]: s for s in catalog["segments"]}
    return {"schema_version": "1.0", "scenes": [
        {"scene_id": f"scene_{i}", "segment_id": sid, "source_start": segments[sid]["start"],
         "source_end": segments[sid]["end"], "caption": caption or " ".join(segments[sid]["transcript"].split()[:6]),
         "source_quote": segments[sid]["transcript"], "selection_reason": SECRET}
        for i, sid in enumerate(ids, 1)]}


def review_of(plan, remark_scene=None):
    return {"schema_version": "1.0", "items": [
        {"scene_id": s["scene_id"], "decision": "revise_caption" if s["scene_id"] == remark_scene else "accept",
         "issue": "i" if s["scene_id"] == remark_scene else "", "evidence": "e" if s["scene_id"] == remark_scene else "",
         "requested_change": "c" if s["scene_id"] == remark_scene else ""} for s in plan["scenes"]]}


class RatingKitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "exp"
        cls.root.mkdir()
        prepare(cls.root)  # Набор Артёма прямо в корне эксперимента: cases.json, sources/, controls/.
        cls.cases = read_json(cls.root / "cases.json")
        cls.feasible = read_json(cls.root / "feasibility.json")
        cls.case = {c["case_id"]: c for c in cls.cases["cases"]}
        cls.make_runs()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def make_runs(cls):
        """Настоящие папки прогонов main.run, ответы моделей подменены: принят сразу, после правки, упал."""
        scenario = {"open-culture-voices_1": "accept", "open-culture-voices_2": "revise", "wikimania-free-knowledge_1": "fail"}
        by_task = {cls.case[c]["task"]: c for c in scenario}

        def build(task, catalog, *, demo=False, **kw):
            return make_plan(catalog, cls.feasible[by_task[task]]["segments"])

        def review(task, catalog, plan, frames, *, demo=False, previous=None, **kw):
            mode = scenario[by_task[task]]
            if mode == "fail":
                raise RuntimeError("модель недоступна")
            return review_of(plan, "scene_2" if mode == "revise" and previous is None else None)

        def revise(task, catalog, plan, review, *, demo=False, **kw):
            fixed = deepcopy(plan)
            fixed["scenes"][1]["caption"] = "Исправленная подпись"
            return fixed

        runs = []
        with patch("main.build_plan", side_effect=build), patch("main.review_plan", side_effect=review), \
             patch("main.revise_plan", side_effect=revise), patch("main.models", return_value={"planner": "p:free", "reviewer": "r:free"}):
            for case_id in scenario:
                case = cls.case[case_id]
                out = cls.root / "runs" / case_id.replace("-", "")[:20]
                try:
                    run(case["task"], cls.root / "sources" / case["source_id"] / "catalog.json", out, False)
                except RuntimeError:
                    pass
                runs.append({"case_id": case_id, "repeat": 1, "run_dir": out.relative_to(cls.root).as_posix()})
        demo_case = cls.case["wikimania-free-knowledge_2"]  # Настоящий демо-путь без подмен.
        run(demo_case["task"], cls.root / "sources" / demo_case["source_id"] / "catalog.json",
            cls.root / "runs/demo", True)
        cls.runs = runs
        cls.base = {"experiment_id": "exp_pilot", "models": {"planner": "p:free", "reviewer": "r:free"},
                    "limits": {"max_revisions": 1, "max_model_attempts": 6, "max_retries_per_run": 2,
                               "max_retries_per_call": 1, "execution_timeout_seconds": 300,
                               "request_timeout_seconds": 120},
                    "planner_prompt_sha256": "1" * 64, "reviewer_prompt_sha256": "2" * 64, "code_revision": None,
                    "code_dirty": None, "repeats_per_case": 1, "rater_ids": ["rater_a", "rater_b"], "notes": "Пилот."}

    def manifest(self):
        return rating_kit.build_manifest(self.root, "cases.json", self.runs, self.base)

    def test_samples_from_real_run_folders(self):
        m = self.manifest()
        by = {(s["case_id"], s["variant"]): s for s in m["samples"]}
        self.assertEqual(sorted(by), [("open-culture-voices_1", "baseline"), ("open-culture-voices_1", "verified"),
                                      ("open-culture-voices_2", "baseline"), ("open-culture-voices_2", "verified"),
                                      ("wikimania-free-knowledge_1", "baseline")])
        # Принят сразу: verified — тот же plan_0. После правки: plan_1. Упавший: только baseline.
        self.assertTrue(by[("open-culture-voices_1", "verified")]["plan_file"].endswith("plan_0.json"))
        self.assertTrue(by[("open-culture-voices_2", "verified")]["plan_file"].endswith("plan_1.json"))
        self.assertEqual(len({s["sample_id"] for s in m["samples"]}), 5)
        self.assertIn("Не начаты:", m["notes"])  # Остальные natural-случаи запланированы, но не начаты.
        self.assertIn("open-culture-voices_3/1", m["notes"])

    def test_samples_reject_demo_and_mismatched_task(self):
        demo = self.runs + [{"case_id": "wikimania-free-knowledge_2", "repeat": 1, "run_dir": "runs/demo"}]
        with self.assertRaisesRegex(ContractError, "демо"):
            rating_kit.build_manifest(self.root, "cases.json", demo, self.base)
        swapped = [dict(self.runs[0], case_id="open-culture-voices_3")]
        with self.assertRaisesRegex(ContractError, "задание"):
            rating_kit.build_manifest(self.root, "cases.json", swapped, self.base)
        outside = [dict(self.runs[0], run_dir="../elsewhere")]
        with self.assertRaises(ContractError):
            rating_kit.build_manifest(self.root, "cases.json", outside, self.base)

    def test_full_rating_flow(self):
        manifest = self.manifest()
        work = Path(tempfile.mkdtemp(dir=self.tmp.name))
        write_json(work / "manifest.json", manifest)
        experiment = rating_kit.Experiment(self.root, manifest)
        packets = rating_kit.build_packets(experiment, work / "packets")
        for rater in ("rater_a", "rater_b"):
            page = (packets / rater / "index.html").read_text(encoding="utf-8")
            for s in manifest["samples"]:
                self.assertIn(s["sample_id"], page)
                self.assertNotIn(s["run_id"], page)
            for hidden in ("baseline", "verified", SECRET, "plan_0", "plan_1"):
                self.assertNotIn(hidden, page)
            self.assertIn("data:image/jpeg;base64,", page)
            template = read_json(packets / rater / "ratings.json")
            self.assertEqual({r["sample_id"] for r in template["ratings"]}, {s["sample_id"] for s in manifest["samples"]})
            with self.assertRaises(ContractError):  # Незаполненный шаблон не проходит.
                validate_ratings(template, manifest)

        # Оценщики заполняют шаблоны: расходятся только по одному образцу.
        ids = sorted(s["sample_id"] for s in manifest["samples"])
        conflict = ids[0]
        for rater in ("rater_a", "rater_b"):
            doc = read_json(packets / rater / "ratings.json")
            for r in doc["ratings"]:
                low = rater == "rater_b" and r["sample_id"] == conflict
                r.update(faithfulness=1 if low else 2, relevance=2, coherence=2, critical_distortion=False,
                         notes="scene_2: подпись шире фрагмента" if low else "")
            (packets / rater / "ratings.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        ratings = rating_kit.merge_ratings(manifest, [packets / "rater_a/ratings.json", packets / "rater_b/ratings.json"])
        write_json(work / "ratings.json", ratings)
        rating_kit.lock_path(work / "ratings.json").write_text(
            rating_kit.digest_file(work / "ratings.json") + "  ratings.json\n", encoding="utf-8")
        rating_kit.check_lock(work / "ratings.json")

        draft, conflicts = rating_kit.adjudication_draft(experiment, ratings)
        self.assertEqual([c["sample_id"] for c in conflicts], [conflict])
        self.assertIn(conflict, rating_kit.conflicts_markdown(experiment, conflicts))
        with self.assertRaises(ContractError):  # Расхождение ещё не разобрано.
            validate_adjudications(draft, ratings, manifest, plan_valid=experiment.plan_valid, complete=True)
        item = next(i for i in draft["items"] if i["sample_id"] == conflict)
        item.update(faithfulness=2, relevance=2, coherence=2, critical_distortion=False, usable=True,
                    decision_note="Подпись scene_2 пересказывает фрагмент без нового факта; итог 2")
        validate_adjudications(draft, ratings, manifest, plan_valid=experiment.plan_valid, complete=True)
        self.assertTrue(all(i["decision_note"] == AGREED_NOTE for i in draft["items"] if i["sample_id"] != conflict))

        table = {(r["case_id"]): r["comparison"] for r in rating_kit.pair_table(experiment, draft)}
        self.assertEqual(table, {"open-culture-voices_1": "same_usable", "open-culture-voices_2": "same_usable",
                                 "wikimania-free-knowledge_1": "unavailable"})

        # Исходные оценки после объединения не меняются.
        changed = read_json(work / "ratings.json")
        changed["ratings"][0]["notes"] = "исправлено задним числом"
        (work / "ratings.json").write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(ContractError, "изменены"):
            rating_kit.check_lock(work / "ratings.json")

    def test_rater_file_must_hold_one_rater(self):
        manifest = self.manifest()
        sid = manifest["samples"][0]["sample_id"]
        both = {"schema_version": "1.0", "experiment_id": "exp_pilot", "ratings": [
            {"sample_id": sid, "rater_id": r, "faithfulness": 2, "relevance": 2, "coherence": 2,
             "critical_distortion": False, "notes": ""} for r in ("rater_a", "rater_b")]}
        path = Path(tempfile.mkdtemp(dir=self.tmp.name)) / "mixed.json"
        write_json(path, both)
        with self.assertRaisesRegex(ContractError, "одного rater_id"):
            rating_kit.merge_ratings(manifest, [path])

    def test_changed_plan_or_cases_detected(self):
        manifest = self.manifest()
        broken = deepcopy(manifest)
        broken["cases_sha256"] = "0" * 64
        with self.assertRaisesRegex(ContractError, "cases.json изменился"):
            rating_kit.Experiment(self.root, broken)
        broken = deepcopy(manifest)
        broken["samples"][0]["plan_sha256"] = "0" * 64
        with self.assertRaisesRegex(ContractError, "SHA-256 плана"):
            rating_kit.Experiment(self.root, broken)


if __name__ == "__main__":
    unittest.main()
