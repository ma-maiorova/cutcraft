"""Стенд: в архиве только белый список, закрытых материалов нет, архив воспроизводим и работает сам по себе."""
import hashlib
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from scripts import build_stand

SMOKE = """
import sys
sys.path.insert(0, ".")
from pathlib import Path
from service import Config, Service
service = Service(Config(demo=True, runs=Path("runs")))
print(sorted(service.sources), service.problem)
run = service.create({"source_id": "open-culture-voices", "task": "Короткое задание для проверки стенда"})
service.execute(run["run_id"])
print(service.public(run["run_id"])["result_status"])
"""


class BuildStandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dest = Path(cls.tmp.name) / "stand"
        cls.values = build_stand.build(cls.dest, allow_dirty=True)
        with tarfile.open(cls.dest / "app.tar.gz") as tar:
            cls.names = tar.getnames()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_only_whitelisted_open_material(self):
        for name in ("service.py", "main.py", "run_context.py", "web/index.html", "web/app.js", "prompts/planner.txt",
                     "scripts/source_bundle.py", "data/sources/open-culture-voices/source-manifest.json",
                     "data/sources/wikimania-free-knowledge/catalog.json"):
            self.assertIn(name, self.names)
        for name in self.names:
            self.assertFalse(name.startswith(("data/catalog.json", "data/frames", "data/transcript", "media", "output",
                                              "tests", "docs", "examples", ".")), name)
            self.assertNotIn(".env", name)
        self.assertTrue(all(n.startswith(("data/sources/open-culture-voices/", "data/sources/wikimania-free-knowledge/"))
                            for n in self.names if n.startswith("data/")))

    def test_space_files_are_filled(self):
        dockerfile = (self.dest / "Dockerfile").read_text(encoding="utf-8")
        readme = (self.dest / "README.md").read_text(encoding="utf-8")
        self.assertIn('"--port", "7860"', dockerfile)
        self.assertIn(f"CUTCRAFT_CODE_REVISION={self.values['revision']}", dockerfile)
        self.assertIn("app_port: 7860", readme)
        self.assertIn(self.values["sha256"], readme)
        self.assertNotIn("{{", dockerfile + readme)
        self.assertEqual(hashlib.sha256((self.dest / "app.tar.gz").read_bytes()).hexdigest(), self.values["sha256"])

    def test_archive_is_reproducible(self):
        with tempfile.TemporaryDirectory() as other:
            again = build_stand.build(Path(other) / "stand", allow_dirty=True)
        self.assertEqual(again["sha256"], self.values["sha256"])

    def test_unpacked_stand_runs_without_repository(self):
        with tempfile.TemporaryDirectory() as app:
            with tarfile.open(self.dest / "app.tar.gz") as tar:
                tar.extractall(app, filter="data")
            result = subprocess.run([sys.executable, "-E", "-s", "-c", SMOKE], cwd=app, capture_output=True, text=True,
                                    timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        lines = result.stdout.strip().splitlines()
        self.assertEqual(lines[0], "['open-culture-voices', 'wikimania-free-knowledge'] None")
        self.assertEqual(lines[-1], "demo_accepted")

    def test_closed_material_is_refused(self):
        original = build_stand.FILES
        build_stand.FILES = original + ["data/catalog.json"]
        try:
            with self.assertRaises(build_stand.ContractError):
                build_stand.collect()
        finally:
            build_stand.FILES = original


if __name__ == "__main__":
    unittest.main()
