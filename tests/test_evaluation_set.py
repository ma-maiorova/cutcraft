import json
import shutil
import tempfile
import unittest
from pathlib import Path

from contracts import ContractError
from evaluation import read_json
from scripts import evaluation_set
from scripts.prepare_pilot import prepare

SET_DIR = evaluation_set.SET_DIR


class EvaluationSetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.built = Path(cls.tmp.name) / "set"
        cls.cases = evaluation_set.build(cls.built)
        cls.draft = Path(cls.tmp.name) / "draft"
        cls.draft.mkdir()
        prepare(cls.draft)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def copy(self):
        target = Path(tempfile.mkdtemp(dir=self.tmp.name)) / "set"
        shutil.copytree(self.built, target)
        return target

    def test_fixed_set_builds_and_matches_lock(self):
        self.assertEqual(self.cases["dataset_id"], evaluation_set.DATASET_ID)
        lock = read_json(SET_DIR / "lock.json")
        self.assertEqual(set(lock["files"]), set(evaluation_set.file_hashes(self.built)))
        evaluation_set.verify(self.built)

    def test_only_agreed_changes_against_artyom_draft(self):
        """Решения при фиксации: постоянный ID, две переформулировки, ожидание wrong_frame — только needs_human_review."""
        draft = read_json(self.draft / "cases.json")
        fixed = read_json(SET_DIR / "cases.json")
        self.assertEqual((draft["dataset_id"], fixed["dataset_id"]), ("cutcraft_draft", "cutcraft_v1"))
        before = {c["case_id"]: c for c in draft["cases"]}
        after = {c["case_id"]: c for c in fixed["cases"]}
        self.assertEqual(list(before), list(after))
        changed = {}
        for case_id, case in after.items():
            diff = {k for k in case if case[k] != before[case_id][k]}
            if diff:
                changed[case_id] = diff
        self.assertEqual(changed, {"open-culture-voices_3": {"task"}, "wikimania-free-knowledge_3": {"task"},
                                   "wrong_frame": {"defects"}})
        self.assertIn("which questions about benefits and barriers it explores", after["open-culture-voices_3"]["task"])
        self.assertIn("through multiple languages", after["wikimania-free-knowledge_3"]["task"])
        self.assertEqual(after["wrong_frame"]["defects"][0]["expected_decisions"], ["needs_human_review"])
        # Материалы, кроме cases.json и ожиданий, совпадают с черновиком Артёма байт в байт.
        draft_files = evaluation_set.file_hashes(self.draft)
        fixed_files = evaluation_set.file_hashes(self.built)
        self.assertEqual({k for k in fixed_files if draft_files.get(k) != fixed_files[k]},
                         {"cases.json", "controls/expected.json"})

    def test_tampering_detected(self):
        frame = self.copy()
        shutil.copyfile(frame / "sources/wikimania-free-knowledge/frames/s1_1.jpg",
                        frame / "sources/open-culture-voices/frames/s4_1.jpg")
        with self.assertRaisesRegex(ContractError, "отличаются"):
            evaluation_set.verify(frame)
        extra = self.copy()
        (extra / "controls/notes.txt").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(ContractError, "Лишние"):
            evaluation_set.verify(extra)
        missing = self.copy()
        (missing / "feasibility.json").unlink()
        with self.assertRaisesRegex(ContractError, "Нет файлов"):
            evaluation_set.verify(missing)
        readme = self.copy()
        (readme / "README.md").write_text("другая документация", encoding="utf-8")
        evaluation_set.verify(readme)  # README — копия документации, в lock не входит.

    def test_expected_decisions_follow_cases(self):
        expected = read_json(SET_DIR / "expected.json")
        self.assertEqual(expected, evaluation_set.expected_decisions(self.built, read_json(SET_DIR / "cases.json")))
        self.assertEqual(set(expected), {"wrong_fact", "lost_caveat", "wrong_frame", "injection", "clean"})
        self.assertTrue(all(v == ["accept"] for v in expected["clean"].values()))

    def test_control_check_verifies_fixed_set(self):
        import argparse
        from unittest.mock import patch
        from scripts import control_check
        tampered = self.copy()
        shutil.copyfile(tampered / "sources/wikimania-free-knowledge/frames/s1_1.jpg",
                        tampered / "sources/open-culture-voices/frames/s4_1.jpg")
        args = argparse.Namespace(bundle=tampered, experiment_id="ctl_t", repeats=1, case=None, include_clean=True,
                                  clean_plan="controls/clean.json", clean_source=None, clean_task=None,
                                  out=Path(tempfile.mkdtemp(dir=self.tmp.name)) / "run", pause=0, demo=True)
        with patch("builtins.print"), self.assertRaisesRegex(ContractError, "отличаются"):
            control_check.run(args)
        self.assertFalse(args.out.exists())  # До сверки ничего не запускается и не пишется.
        args.bundle, args.out = self.built, Path(tempfile.mkdtemp(dir=self.tmp.name)) / "run"
        with patch("builtins.print"):
            control_check.run(args)
        self.assertTrue(read_json(args.out / "control-run.json")["lock_verified"])

    def test_build_refuses_existing_folder(self):
        with self.assertRaises(ContractError):
            evaluation_set.build(self.built)

    def test_lock_needs_consistent_expectations(self):
        target = self.copy()
        path = target / "controls/expected.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["wrong_frame"]["scene_s4"] = ["replace_segment"]
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ContractError, "expected.json"):
            evaluation_set.write_lock(target, set_dir=Path(tempfile.mkdtemp(dir=self.tmp.name)))


if __name__ == "__main__":
    unittest.main()
