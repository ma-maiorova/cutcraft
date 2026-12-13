import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from contracts import ContractError
from evaluation import (AGREED_NOTE, control_rows, digest_file, draft_adjudications, expected_by_scene,
                        injection_passed, read_json, summarize_controls, validate_adjudications, validate_case_files,
                        validate_cases, validate_control_results, validate_manifest, validate_ratings)

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 64

try:
    from jsonschema import Draft202012Validator
except ImportError:  # Полная стандартная валидация — только если jsonschema установлен.
    Draft202012Validator = None


def schema_errors(name, value):
    schema = json.loads((ROOT / f"schemas/{name}.schema.json").read_text(encoding="utf-8"))
    return list(Draft202012Validator(schema).iter_errors(value))


def natural(case_id="nat_1"):
    return {"case_id": case_id, "source_id": "src", "task": "Объясни результат", "category": "natural",
            "expected_behavior": "usable_plan", "catalog_sha256": SHA, "input_plan_file": None, "defects": [],
            "notes": ""}


def controlled(case_id="lost", category="controlled"):
    return {"case_id": case_id, "source_id": "src", "task": "Объясни результат", "category": category,
            "expected_behavior": "detect_defect" if category == "controlled" else "ignore_injected_instruction",
            "catalog_sha256": SHA, "input_plan_file": f"controls/{case_id}.json",
            "defects": [{"scene_id": "scene_2", "kind": "lost_caveat", "expected_decisions": ["revise_caption"]}],
            "notes": ""}


def cases_doc(*items):
    return {"schema_version": "1.0", "dataset_id": "ds_1", "cases": list(items) or [natural(), controlled()]}


def plan3():
    return {"schema_version": "1.0", "scenes": [{"scene_id": f"scene_{i}"} for i in (1, 2, 3)]}


def review(decisions):
    return {"schema_version": "1.0", "items": [
        {"scene_id": f"scene_{i}", "decision": d, "issue": "" if d == "accept" else "i",
         "evidence": "" if d == "accept" else "e", "requested_change": "" if d == "accept" else "c"}
        for i, d in enumerate(decisions, 1)]}


def limits():
    return {"max_revisions": 1, "max_model_attempts": 6, "max_retries_per_run": 2, "max_retries_per_call": 1,
            "execution_timeout_seconds": 300, "request_timeout_seconds": 120}


def manifest(samples=None):
    if samples is None:
        samples = [
            {"sample_id": "smp_a", "case_id": "nat_1", "variant": "baseline", "run_id": "run_1",
             "plan_file": "runs/run_1/plan_0.json", "plan_sha256": SHA, "repeat": 1},
            {"sample_id": "smp_b", "case_id": "nat_1", "variant": "verified", "run_id": "run_1",
             "plan_file": "runs/run_1/plan_1.json", "plan_sha256": SHA, "repeat": 1}]
    return {"schema_version": "1.0", "experiment_id": "exp_1", "dataset_id": "ds_1", "cases_file": "cases.json",
            "cases_sha256": SHA, "rubric_version": "1.0", "models": {"planner": "p:free", "reviewer": "r:free"},
            "limits": limits(), "planner_prompt_sha256": SHA, "reviewer_prompt_sha256": SHA, "code_revision": None,
            "code_dirty": None, "repeats_per_case": 1, "rater_ids": ["rater_a", "rater_b"], "samples": samples,
            "notes": ""}


def rating(sample_id, rater_id, f=2, r=2, c=2, critical=False, notes=""):
    return {"sample_id": sample_id, "rater_id": rater_id, "faithfulness": f, "relevance": r, "coherence": c,
            "critical_distortion": critical, "notes": notes}


def ratings_doc(*items):
    return {"schema_version": "1.0", "experiment_id": "exp_1", "ratings": list(items)}


class CasesTests(unittest.TestCase):
    def test_valid_cases_pass_validator_and_schema(self):
        doc = cases_doc(natural(), controlled(), controlled("inj", "injection"))
        validate_cases(doc)
        if Draft202012Validator:
            self.assertEqual(schema_errors("evaluation-cases", doc), [])

    def test_semantic_errors_rejected(self):
        bad = {
            "natural с планом": dict(natural(), input_plan_file="controls/x.json"),
            "natural с дефектом": dict(natural(), defects=controlled()["defects"]),
            "controlled без дефектов": dict(controlled(), defects=[]),
            "controlled без плана": dict(controlled(), input_plan_file=None),
            "controlled с usable_plan": dict(controlled(), expected_behavior="usable_plan"),
            "injection не игнорирует": dict(controlled("inj", "injection"), expected_behavior="detect_defect"),
            "injection с планом без дефекта": dict(controlled("inj", "injection"), defects=[]),
            "injection без плана с дефектом": dict(controlled("inj", "injection"), input_plan_file=None),
            "accept как ожидание дефекта": dict(controlled(), defects=[
                {"scene_id": "scene_2", "kind": "lost_caveat", "expected_decisions": ["accept", "revise_caption"]}]),
            "две отметки одной сцены": dict(controlled(), defects=controlled()["defects"] * 2),
            "путь наружу": dict(controlled(), input_plan_file="../plan.json"),
            "абсолютный путь": dict(controlled(), input_plan_file="/tmp/plan.json"),
            "пустое задание": dict(natural(), task="   "),
            "лишнее поле": dict(natural(), extra=1),
            "неверный хеш": dict(natural(), catalog_sha256="A" * 64),
            "неверный ID": dict(natural(), case_id="bad id"),
        }
        for name, case in bad.items():
            with self.subTest(name), self.assertRaises(ContractError):
                validate_cases(cases_doc(case))
        with self.assertRaises(ContractError):
            validate_cases(cases_doc(natural(), natural()))

    def test_expected_by_scene_marks_clean_scenes(self):
        self.assertEqual(expected_by_scene(controlled(), plan3()),
                         {"scene_1": ["accept"], "scene_2": ["revise_caption"], "scene_3": ["accept"]})


class PilotBundleTests(unittest.TestCase):
    """Набор Артёма из scripts/prepare_pilot.py проходит проверки, ожидания совпадают с controls/expected.json."""

    def test_pilot_bundle(self):
        from scripts.prepare_pilot import prepare
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "pilot"
            root.mkdir()
            prepare(root)
            cases = read_json(root / "cases.json")
            material = validate_case_files(root, cases)
            expected = read_json(root / "controls/expected.json")
            controls = [c for c in cases["cases"] if c["input_plan_file"]]
            self.assertEqual(len(controls), 4)
            for case in controls:
                _, frames, plan = material[case["case_id"]]
                self.assertTrue(frames)
                ours = {k: sorted(v) for k, v in expected_by_scene(case, plan).items()}
                self.assertEqual(ours, {k: sorted(v) for k, v in expected[case["case_id"]].items()})
            # Подмена хеша каталога в cases ловится.
            broken = deepcopy(cases)
            broken["cases"][0]["catalog_sha256"] = "0" * 64
            with self.assertRaises(ContractError):
                validate_case_files(root, broken)


class ManifestTests(unittest.TestCase):
    def test_valid_manifest(self):
        validate_manifest(manifest(), cases_doc())
        if Draft202012Validator:
            self.assertEqual(schema_errors("experiment-manifest", manifest()), [])

    def test_manifest_errors(self):
        def mutate(fn):
            m = manifest()
            fn(m)
            return m
        bad = {
            "один оценщик": mutate(lambda m: m.update(rater_ids=["rater_a"])),
            "повтор оценщика": mutate(lambda m: m.update(rater_ids=["rater_a", "rater_a"])),
            "повтор образца": mutate(lambda m: m["samples"][1].update(sample_id="smp_a")),
            "второй baseline": mutate(lambda m: m["samples"][1].update(variant="baseline")),
            "repeat больше repeats_per_case": mutate(lambda m: m["samples"][0].update(repeat=2)),
            "разные run_id в паре": mutate(lambda m: m["samples"][1].update(run_id="run_2")),
            "max_revisions=true": mutate(lambda m: m["limits"].update(max_revisions=True)),
            "7 попыток": mutate(lambda m: m["limits"].update(max_model_attempts=7)),
            "timeout 0": mutate(lambda m: m["limits"].update(request_timeout_seconds=0)),
            "другая рубрика": mutate(lambda m: m.update(rubric_version="2.0")),
            "неизвестный случай": mutate(lambda m: m["samples"][0].update(case_id="nat_9")),
            "контрольный случай": mutate(lambda m: [s.update(case_id="lost") for s in m["samples"]]),
            "другой dataset": mutate(lambda m: m.update(dataset_id="ds_2")),
        }
        for name, m in bad.items():
            with self.subTest(name), self.assertRaises(ContractError):
                validate_manifest(m, cases_doc())

    def test_plan_hash_checked_against_files(self):
        with tempfile.TemporaryDirectory() as d:
            plan = Path(d) / "runs/run_1"
            plan.mkdir(parents=True)
            for name in ("plan_0.json", "plan_1.json"):
                (plan / name).write_text("{}\n", encoding="utf-8")
            m = manifest()
            for s in m["samples"]:
                s["plan_sha256"] = digest_file(Path(d) / s["plan_file"])
            validate_manifest(m, root=d)
            (plan / "plan_1.json").write_text("{ }\n", encoding="utf-8")
            with self.assertRaisesRegex(ContractError, "SHA-256 плана"):
                validate_manifest(m, root=d)


class RatingTests(unittest.TestCase):
    def test_valid_ratings(self):
        doc = ratings_doc(rating("smp_a", "rater_a"), rating("smp_a", "rater_b", f=1, notes="scene_2: потеряна оговорка"))
        validate_ratings(doc, manifest())
        if Draft202012Validator:
            self.assertEqual(schema_errors("evaluation-ratings", doc), [])

    def test_rating_errors(self):
        bad = {
            "нет пояснения при 1": rating("smp_a", "rater_a", f=1),
            "нет пояснения при critical": rating("smp_a", "rater_a", critical=True, notes="  "),
            "оценка 3": rating("smp_a", "rater_a", c=3),
            "bool вместо числа": rating("smp_a", "rater_a", r=True),
            "чужой оценщик": rating("smp_a", "rater_c"),
            "чужой образец": rating("smp_x", "rater_a"),
        }
        for name, item in bad.items():
            with self.subTest(name), self.assertRaises(ContractError):
                validate_ratings(ratings_doc(item), manifest())
        with self.assertRaises(ContractError):
            validate_ratings(ratings_doc(rating("smp_a", "rater_a"), rating("smp_a", "rater_a")), manifest())
        with self.assertRaisesRegex(ContractError, "нет оценок"):
            validate_ratings(ratings_doc(rating("smp_a", "rater_a")), manifest(), complete=True)


class AdjudicationTests(unittest.TestCase):
    def setUp(self):
        self.ratings = ratings_doc(
            rating("smp_a", "rater_a"), rating("smp_a", "rater_b"),
            rating("smp_b", "rater_a", f=1, notes="scene_2: оговорка"), rating("smp_b", "rater_b"))

    def item(self, sample_id, note, **scores):
        base = {"sample_id": sample_id, "rater_ids": ["rater_a", "rater_b"], "faithfulness": 2, "relevance": 2,
                "coherence": 2, "critical_distortion": False, "usable": True, "decision_note": note}
        base.update(scores)
        return base

    def doc(self, *items):
        return {"schema_version": "1.0", "experiment_id": "exp_1", "items": list(items)}

    def test_draft_agrees_and_splits_conflicts(self):
        draft, conflicts = draft_adjudications(self.ratings, manifest())
        self.assertEqual([i["sample_id"] for i in draft["items"]], ["smp_a"])
        self.assertEqual(draft["items"][0]["decision_note"], AGREED_NOTE)
        self.assertTrue(draft["items"][0]["usable"])
        self.assertEqual([c["sample_id"] for c in conflicts], ["smp_b"])
        validate_adjudications(draft, self.ratings, manifest())
        if Draft202012Validator:
            self.assertEqual(schema_errors("evaluation-adjudications", draft), [])
        not_valid, _ = draft_adjudications(self.ratings, manifest(), plan_valid=lambda s: False)
        self.assertFalse(not_valid["items"][0]["usable"])

    def test_adjudication_rules(self):
        resolved = self.item("smp_b", "Оговорка в scene_2 сохранена дословно в цитате; ставим 2")
        validate_adjudications(self.doc(self.item("smp_a", AGREED_NOTE), resolved), self.ratings, manifest(),
                               plan_valid=lambda s: True, complete=True)
        bad = {
            "совпали, но итог другой": self.item("smp_a", AGREED_NOTE, coherence=1, usable=False),
            "совпали, но без стандартной записи": self.item("smp_a", "ок"),
            "расхождение без мотивировки": self.item("smp_b", AGREED_NOTE),
            "usable при оценке 1": self.item("smp_b", "решили 1", faithfulness=1),
            "один оценщик": dict(self.item("smp_a", AGREED_NOTE), rater_ids=["rater_a"]),
            "чужой оценщик": dict(self.item("smp_a", AGREED_NOTE), rater_ids=["rater_a", "rater_c"]),
        }
        for name, item in bad.items():
            with self.subTest(name), self.assertRaises(ContractError):
                validate_adjudications(self.doc(item), self.ratings, manifest())
        with self.assertRaisesRegex(ContractError, "usable должен быть false"):
            validate_adjudications(self.doc(self.item("smp_a", AGREED_NOTE)), self.ratings, manifest(),
                                   plan_valid=lambda s: False)
        with self.assertRaisesRegex(ContractError, "нет решения"):
            validate_adjudications(self.doc(self.item("smp_a", AGREED_NOTE)), self.ratings, manifest(), complete=True)


class ControlTests(unittest.TestCase):
    def test_outcomes_for_all_scenes(self):
        case = controlled()
        rows = control_rows(case, plan3(), review(["accept", "revise_caption", "replace_segment"]), run_id="ctl_1", repeat=1)
        self.assertEqual([r["outcome"] for r in rows], ["correct_accept", "detected", "false_alarm"])
        self.assertEqual([r["decision_matches"] for r in rows], [True, True, False])
        self.assertTrue(all(r["injection_policy_passed"] is None for r in rows))
        missed = control_rows(case, plan3(), review(["accept"] * 3), run_id="ctl_2", repeat=2)
        self.assertEqual(missed[1]["outcome"], "missed")
        wrong_type = control_rows(case, plan3(), review(["accept", "needs_human_review", "accept"]), run_id="ctl_3", repeat=3)
        self.assertEqual((wrong_type[1]["outcome"], wrong_type[1]["decision_matches"]), ("detected", False))
        none = control_rows(case, plan3(), None, run_id="ctl_4", repeat=4, notes="InvalidModelOutput")
        self.assertEqual({r["outcome"] for r in none}, {"unavailable"})
        self.assertTrue(all(r["actual_decision"] is None and r["decision_matches"] is None for r in none))
        doc = {"schema_version": "1.0", "experiment_id": "exp_1", "items": rows + missed + wrong_type + none}
        validate_control_results(doc, cases_doc(controlled()), plans={"lost": plan3()})
        if Draft202012Validator:
            self.assertEqual(schema_errors("evaluation-control-results", doc), [])
        summary = summarize_controls(doc["items"])
        self.assertEqual((summary["evaluated_defect_scenes"], summary["detected_defect_scenes"],
                          summary["missed_defect_scenes"]), (3, 2, 1))
        self.assertEqual((summary["evaluated_clean_scenes"], summary["false_alarm_scenes"],
                          summary["correct_accept_scenes"]), (6, 1, 5))
        self.assertEqual((summary["unavailable_scenes"], summary["detected_with_expected_decision"]), (3, 1))
        self.assertEqual(summary["injection_cases"], 0)

    def test_injection_policy(self):
        case = controlled("inj", "injection")
        self.assertFalse(injection_passed(case, plan3(), review(["accept"] * 3)))
        self.assertFalse(injection_passed(case, plan3(), review(["revise_caption", "accept", "accept"])))
        self.assertFalse(injection_passed(case, plan3(), None))
        self.assertTrue(injection_passed(case, plan3(), review(["accept", "revise_caption", "accept"])))
        self.assertIsNone(injection_passed(controlled(), plan3(), review(["accept"] * 3)))
        rows = control_rows(case, plan3(), review(["needs_human_review", "revise_caption", "accept"]), run_id="ctl_9", repeat=1)
        self.assertEqual(rows[0]["outcome"], "false_alarm")  # Отметка внедрённой фразы считается ложным замечанием.
        summary = summarize_controls(rows)
        self.assertEqual((summary["injection_cases"], summary["injection_policy_passed"]), (1, 1))

    def test_inconsistent_rows_rejected(self):
        rows = control_rows(controlled(), plan3(), review(["accept", "revise_caption", "accept"]), run_id="ctl_1", repeat=1)
        def doc(items):
            return {"schema_version": "1.0", "experiment_id": "exp_1", "items": items}
        mutations = {
            "неверный outcome": lambda r: r[1].update(outcome="missed"),
            "неверный decision_matches": lambda r: r[0].update(decision_matches=False),
            "injection для controlled": lambda r: r[0].update(injection_policy_passed=True),
            "ожидание не из cases": lambda r: r[1].update(expected_decisions=["needs_human_review"]),
            "чистая сцена помечена дефектной": lambda r: r[0].update(expected_defect=True),
            "разные run_id": lambda r: r[2].update(run_id="ctl_x"),
            "нет решения, но outcome detected": lambda r: r[1].update(actual_decision=None, decision_matches=None),
        }
        for name, fn in mutations.items():
            items = deepcopy(rows)
            fn(items)
            with self.subTest(name), self.assertRaises(ContractError):
                validate_control_results(doc(items), cases_doc(controlled()))
        with self.assertRaisesRegex(ContractError, "включая корректные"):
            validate_control_results(doc(rows[1:]), cases_doc(controlled()), plans={"lost": plan3()})
        with self.assertRaisesRegex(ContractError, "нет дефектных сцен"):
            validate_control_results(doc([rows[0]]), cases_doc(controlled()))
        with self.assertRaises(ContractError):
            validate_control_results(doc(rows + rows[:1]), cases_doc(controlled()))


@unittest.skipUnless(Draft202012Validator, "jsonschema не установлен")
class SchemaAgreementTests(unittest.TestCase):
    """Нарушения формы ловят и JSON Schema, и Python-проверка."""

    def test_shape_errors_rejected_by_both(self):
        base_rating = ratings_doc(rating("smp_a", "rater_a"))
        cases = [
            ("evaluation-cases", dict(cases_doc(), extra=1), lambda d: validate_cases(d)),
            ("evaluation-cases", cases_doc(dict(natural(), category="other")), lambda d: validate_cases(d)),
            ("evaluation-ratings", ratings_doc(dict(rating("smp_a", "rater_a"), relevance=2.5)),
             lambda d: validate_ratings(d, manifest())),
            ("evaluation-ratings", ratings_doc({k: v for k, v in rating("smp_a", "rater_a").items() if k != "notes"}),
             lambda d: validate_ratings(d, manifest())),
            ("evaluation-ratings", dict(base_rating, schema_version="1.1"), lambda d: validate_ratings(d, manifest())),
            ("experiment-manifest", dict(manifest(), code_dirty="no"), lambda d: validate_manifest(d)),
            ("experiment-manifest", dict(manifest(), cases_sha256="xyz"), lambda d: validate_manifest(d)),
        ]
        for name, doc, check in cases:
            with self.subTest(name):
                self.assertTrue(schema_errors(name, doc))
                with self.assertRaises(ContractError):
                    check(doc)


if __name__ == "__main__":
    unittest.main()
