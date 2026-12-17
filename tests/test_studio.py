"""Public studio boundary tests. No Gradio, model or network dependency."""
import json
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
from unittest.mock import patch

from model_client import ModelError
from scripts import build_studio
from studio import AUTO, ROOT, InputError, execute, matching_source, normalize_upload, worker


class StudioTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def test_auto_task_and_html_when_movie_missing(self):
        with patch("studio.render", side_effect=RuntimeError("test")):
            result = execute(self.work, "open-culture-voices", "  ", True)
        self.assertEqual(result, {"status": "demo_accepted", "video": None})
        report = (self.work / "public/report.html").read_text(encoding="utf-8")
        for text in (AUTO, "CC BY 3.0", "data:image/jpeg", "ДЕМО"):
            self.assertIn(text, report)
        self.assertNotIn("file://", report)
        self.assertNotIn("catalog_path", report)

    def test_partial_report_keeps_plan_but_hides_provider_details(self):
        with patch("main.review_plan", side_effect=ModelError("HTTP 429 private provider text")):
            result = execute(self.work, "open-culture-voices", "test", True)
        self.assertTrue(result["partial"])
        report = (self.work / "public/report.html").read_text(encoding="utf-8")
        self.assertIn("plan_0.json", report)
        self.assertIn("Лимит", report)
        self.assertNotIn("private provider text", report)
        self.assertNotIn("catalog_path", report)

    def test_source_is_allowlisted(self):
        for name in ("../data", "shtern_big_bang", "upload"):
            with self.assertRaises(InputError):
                execute(self.work, name, "", True)

    def test_fails_before_transcoding_invalid_video(self):
        video = self.work / "test.mp4"
        video.write_bytes(b"test")
        for duration, streams in ((301, []), (9, []), (60, [{"codec_type": "video"}]),
                                  (60, [{"codec_type": "audio"}])):
            probe = {"format": {"duration": duration}, "streams": streams}
            with patch("studio.subprocess.check_output", return_value=json.dumps(probe)), \
                    patch("studio.subprocess.run") as transcode, self.assertRaises(InputError):
                normalize_upload(video, self.work / "normalized.mp4")
            transcode.assert_not_called()

    def test_unavailable_duration_is_an_input_error(self):
        video = self.work / "no-duration.mp4"
        video.write_bytes(b"test")
        for value in ("N/A", None, "NaN"):
            with self.subTest(value=value), patch(
                "studio.subprocess.check_output", return_value=json.dumps({"format": {"duration": value}})
            ), self.assertRaisesRegex(InputError, "длительность"):
                normalize_upload(video, self.work / "normalized.mp4")

    def test_library_reuse_requires_identical_contents_and_transcript(self):
        original = self.work / "media/ryazan-post.mp4"
        original.parent.mkdir()
        upload = self.work / "renamed.mp4"
        prefix = b"x" * (1024 * 1024)
        original.write_bytes(prefix + b"a")
        upload.write_bytes(original.read_bytes())
        with patch("studio.ROOT", self.work):
            self.assertIsNone(matching_source(upload))
            transcript = self.work / "data/prepared/ryazan-post/transcript.json"
            transcript.parent.mkdir(parents=True)
            transcript.write_text("{}")
            self.assertEqual(matching_source(upload), "ryazan-post")
            upload.write_bytes(prefix + b"b")
            self.assertIsNone(matching_source(upload))

    def test_upload_path_uses_ingest_and_explicit_video(self):
        catalog = ROOT / "data/sources/wikimania-free-knowledge/catalog.json"
        with patch("studio.normalize_upload") as normalize, patch("studio.ingest", return_value=catalog) as ingest:
            execute(self.work, "upload", "Покажи пример", True, self.work / "example.mov")
        normalize.assert_called_once()
        self.assertEqual(ingest.call_args.args[0], self.work / "video.mp4")

    def test_failure_does_not_expose_provider_text(self):
        job = dict(source="open-culture-voices", task="", demo=False, upload=None)
        (self.work / "request.json").write_text(json.dumps(job))
        with patch("studio.run", side_effect=ModelError("HTTP 429 private provider text")):
            worker(self.work)
        message = json.loads((self.work / "result.json").read_text())["error"]
        self.assertIn("Лимит", message)
        self.assertNotIn("private", message)

    def test_studio_build_contains_only_selected_data(self):
        dest = self.work / "studio-build"
        build_studio.stage(dest)
        self.assertEqual((dest / "runtime_protocols.py").read_bytes(),
                         (ROOT / "runtime_protocols.py").read_bytes())
        subprocess.run([sys.executable, "-c", "import studio; from run_context import Limits; Limits()"],
                       cwd=dest, check=True)
        self.assertTrue((dest / "Dockerfile").exists())
        self.assertTrue((dest / "data/studio/preview-extras.json").exists())
        self.assertFalse((dest / "README.md").exists())
        self.assertFalse((dest / ".env").exists())
        self.assertFalse((dest / "output").exists())
        self.assertFalse((dest / "data/catalog.json").exists())
        self.assertEqual({p.name for p in (dest / "data/sources").iterdir()}, set(build_studio.ORIGINALS))
        self.assertEqual(set(build_studio.ORIGINALS), {"open-culture-voices", "shtern_big_bang", "ryazan-post"})
        post = json.loads((dest / "data/sources/ryazan-post/catalog.json").read_text())
        self.assertTrue(post["segments"][-1]["transcript"].endswith("обрабатывается."))
        self.assertFalse((dest / "data/studio/orbit.webm").exists())
        self.assertEqual(json.loads((dest / "data/sources/shtern_big_bang/catalog.json").read_text()),
                         json.loads((ROOT / "data/catalog.json").read_text()))
        with self.assertRaises(ValueError):
            build_studio.stage(dest)
