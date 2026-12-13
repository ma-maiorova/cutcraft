import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from contracts import ContractError, validate_catalog, validate_plan
from planner import build_plan
from scripts import ingest, render_short

ROOT = Path(__file__).resolve().parents[1]


class IngestTests(unittest.TestCase):
    def test_fragmenter_prefers_sentence_and_keeps_each_word(self):
        words = [{"word": " Start.", "start": 0, "end": 4}]
        words += [{"word": " next", "start": time, "end": time + 1} for time in range(4, 20)]
        fragments = list(ingest.speech_fragments(words))
        self.assertEqual(fragments[0], words[:1])
        self.assertEqual([word for fragment in fragments for word in fragment], words)

    def test_transcript_replay_builds_a_portable_catalog(self):
        words = [{"word": " A complete sentence.", "start": start, "end": start + 8}
                 for start in (0, 9, 18)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.webm"
            source.write_bytes(b"source")
            transcript = root / "input.json"
            transcript.write_text(json.dumps({"language": "en", "segments": [{"words": words}]}))
            destination = root / "data"

            def assets(video, folder, ident, start, end):
                paths = f"clips/{ident}.mp4", f"frames/{ident}.jpg"
                for path in paths:
                    (folder / path).touch()
                return paths[0], [paths[1]]

            with patch.object(ingest.shutil, "which", return_value="/ffmpeg"), \
                    patch.object(ingest, "source_duration", return_value=30), \
                    patch.object(ingest, "extract_assets", side_effect=assets):
                catalog_path = ingest.ingest(source, destination, transcript_path=transcript)
            catalog = validate_catalog(json.loads(catalog_path.read_text()))
            self.assertEqual((destination / catalog["video_path"]).read_bytes(), source.read_bytes())
            self.assertEqual(json.loads((destination / catalog["transcript_path"]).read_text()),
                             json.loads(transcript.read_text()))
            for segment in catalog["segments"]:
                self.assertTrue((destination / segment["clip_path"]).is_file())
                self.assertTrue((destination / segment["frame_paths"][0]).is_file())
            self.assertEqual([s["words"][0] for s in catalog["segments"]], words)
            with self.assertRaisesRegex(ingest.IngestError, "уже существует"):
                ingest.ingest(source, destination, transcript_path=transcript)


class Catalog11Tests(unittest.TestCase):
    def setUp(self):
        self.catalog = json.loads((ROOT / "examples/catalog.json").read_text())
        self.catalog["schema_version"] = "1.1"
        self.catalog["video_path"] = "source.webm"
        segment = self.catalog["segments"][0]
        midpoint = segment["start"] + 1
        segment.update(transcript="Первая вторая.", clip_path="clips/s1.mp4", words=[
            {"word": " Первая", "start": segment["start"], "end": midpoint},
            {"word": " вторая.", "start": midpoint, "end": segment["end"]},
        ])

    def test_legacy_version_remains_strict(self):
        self.catalog["schema_version"] = "1.0"
        with self.assertRaises(ContractError):
            validate_catalog(self.catalog)
        del self.catalog["video_path"]
        with self.assertRaises(ContractError):
            validate_catalog(self.catalog)

    def test_media_paths_cannot_escape_catalog(self):
        for path in ("../source.webm", "/source.webm", "D:/source.webm", "sub/../source.webm"):
            with self.subTest(path=path):
                self.catalog["video_path"] = path
                with self.assertRaises(ContractError):
                    validate_catalog(self.catalog)

    def test_word_timing_must_be_ordered_and_match_text(self):
        for changes in ({"start": 0}, {"end": 900}, {"word": " подмена"}):
            catalog = deepcopy(self.catalog)
            catalog["segments"][0]["words"][1].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ContractError):
                validate_catalog(catalog)

    def test_scene_subtitles_and_quote_use_only_words_in_its_bounds(self):
        plan = build_plan("Задание", self.catalog, demo=True)
        scene, source = plan["scenes"][0], self.catalog["segments"][0]
        scene.update(source_start=source["words"][1]["start"], source_quote="вторая.")
        validate_plan(plan, self.catalog)

        bounded = render_short.words_in_bounds(source["words"], scene["source_start"], scene["source_end"])
        subtitles = list(render_short.subtitle_chunks(bounded, scene["source_start"], scene["source_end"]))
        self.assertEqual(subtitles, [("вторая.", 0, scene["source_end"] - scene["source_start"])])

        scene["source_quote"] = "Первая"
        with self.assertRaisesRegex(ContractError, "Цитата"):
            validate_plan(plan, self.catalog)
        scene["source_start"] += 0.1
        with self.assertRaisesRegex(ContractError, "Границы сцены"):
            validate_plan(plan, self.catalog)
