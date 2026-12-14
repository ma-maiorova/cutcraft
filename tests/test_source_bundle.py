import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from contracts import ContractError, validate_plan
from main import resolve_frames, run
from reviewer import load_scene_images
from scripts.prepare_pilot import OPEN, PRIVATE, ROOT, WIKI, copy_source, prepare
from scripts.source_bundle import MANIFEST, META, digest, export, read, verify, write


class BundleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src = self.root / OPEN
        copy_source(ROOT / "data/sources" / OPEN, self.src)
        self.manifest = self.src / MANIFEST
        self.m = read(self.manifest)
        self.frame = self.src / self.m["assets"][0]["file"]

    def update(self):
        self.manifest.write_text(json.dumps(self.m), encoding="utf-8")

    def test_roundtrip_from_local_11(self):
        raw = read(self.src / "catalog.json")
        raw.update(schema_version="1.1", language="en", video_path="source.webm")
        for seg in raw["segments"]:
            seg.update(clip_path="unused.mp4", words=[dict(start=seg["start"], end=seg["end"],
                                                           word=seg["transcript"])])
        source = self.src / "local.json"
        write(source, raw)
        dest = self.root / "portable"
        meta = {k: self.m[k] for k in META}
        export(source, dest, meta)
        self.assertEqual(verify(dest)[1], read(self.src / "catalog.json"))
        self.assertEqual(read(source), raw)
        with self.assertRaises(ValueError):
            export(source, dest, meta)

    def test_tampering_stops_before_planning(self):
        with self.frame.open("ab") as f:
            f.write(b"x")
        with patch("main.build_plan") as planner, self.assertRaises(ContractError):
            run("test", self.src / "catalog.json", self.root / "run", demo=True)
        planner.assert_not_called()

    def test_exact_bytes(self):
        with (self.src / "catalog.json").open("ab") as f:
            f.write(b" ")
        with self.assertRaises(ContractError):
            verify(self.src)

    def test_coverage(self):
        for key in ("checks", "assets"):
            for duplicate in (True, False):
                self.m = read(ROOT / "data/sources" / OPEN / MANIFEST)
                items = self.m[key]
                if duplicate:
                    items[-1] = items[0]
                else:
                    items.pop()
                self.update()
                with self.assertRaises(ContractError):
                    verify(self.src)

    def test_verification_states(self):
        self.assertEqual(verify(self.src)[2], "unverified")
        self.m["checks"][0]["state"] = "verified"
        self.update()
        self.assertEqual(verify(self.src)[2], "partial")
        for item in self.m["checks"]:
            item["state"] = "verified"
        self.update()
        self.assertEqual(verify(self.src)[2], "verified")

    def test_signature_and_size_even_with_matching_hash(self):
        for data in (b"not a jpeg", b"\xff\xd8\xff" + bytes(4194304)):
            self.frame.write_bytes(data)
            self.m["assets"][0]["sha256"] = digest(self.frame)
            self.update()
            with self.assertRaises(ContractError):
                verify(self.src)

    def test_escape_and_symlink(self):
        outside = self.root / "photo.jpg"
        self.frame.rename(outside)
        self.frame.symlink_to(outside)
        with self.assertRaises(ContractError):
            verify(self.src)
        for path in ("../catalog.json", "/catalog.json", "file:///catalog.json"):
            self.m["catalog_file"] = path
            self.update()
            with self.assertRaises(ContractError):
                verify(self.src)

    def test_three_scene_limit(self):
        path = self.src / "catalog.json"
        c = read(path)
        c["segments"][0]["frame_paths"] *= 12
        path.write_text(json.dumps(c), encoding="utf-8")
        self.m["catalog_sha256"] = digest(path)
        self.update()
        with self.assertRaisesRegex(ContractError, "лимит"):
            verify(self.src)

    def test_experiment_materials(self):
        folder = self.root / "pilot"
        prepare(folder)
        cases = read(folder / "cases.json")["cases"]
        evidence = read(folder / "feasibility.json")
        self.assertEqual(len(evidence), 9)
        self.assertEqual(len(cases), 13)
        for case in cases:
            name = case["source_id"]
            base = folder / ("sources" if name in (OPEN, WIKI, PRIVATE) else "controls") / name
            manifest, c, _ = verify(base)
            self.assertEqual(manifest["catalog_sha256"], case["catalog_sha256"])
            if case["input_plan_file"]:
                plan = validate_plan(read(folder / case["input_plan_file"]), c)
            else:
                ids = evidence[case["case_id"]]["segments"]
                plan = {"scenes": [dict(scene_id=s, segment_id=s) for s in ids]}
            self.assertTrue(load_scene_images(c, plan, resolve_frames(c, base)))
        original = verify(folder / "sources" / OPEN)[0]
        self.assertEqual(original, self.m)
        changed = verify(folder / "controls/wrong_frame")[0]
        self.assertNotEqual(original["assets"], changed["assets"])
        self.assertNotEqual(original["catalog_sha256"], verify(folder / "controls/injection")[0]["catalog_sha256"])
