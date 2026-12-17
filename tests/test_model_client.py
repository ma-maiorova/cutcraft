import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from model_client import ModelError, check_free_model, load_environment, settings, chat_json
from planner import build_plan, revise_plan
import json

class ModelClientTests(unittest.TestCase):
    def test_paid_or_unknown_model_rejected(self):
        paid = {"id": "test:free", "pricing": {"prompt": "1", "completion": "0"}}
        with self.assertRaises(ModelError):
            check_free_model([paid], "test:free")
        with self.assertRaises(ModelError):
            check_free_model([], "test:free")

    def test_vision_required(self):
        model = {"id": "test:free", "pricing": {"prompt": "0", "completion": "0"}}
        with self.assertRaises(ModelError):
            check_free_model([model], "test:free", vision=True)

    def test_dotenv_does_not_override_shell(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"TEXT_MODEL_NAME": "shell:free"}, clear=True):
            p = Path(d)/".env"
            p.write_text("TEXT_MODEL_NAME=file:free\nOPENROUTER_API_KEY=example\n")
            load_environment(p)
            self.assertEqual(os.environ["TEXT_MODEL_NAME"], "shell:free")
            self.assertEqual(os.environ["OPENROUTER_API_KEY"], "example")

    def test_non_official_endpoint_rejected_before_network(self):
        with patch("model_client.load_environment"), patch.dict(os.environ, {"OPENROUTER_BASE_URL":"https://example.com"}, clear=True):
            with self.assertRaises(ModelError):
                settings("TEXT_MODEL_NAME")

    def test_live_planner_validates_model_result(self):
        root = Path(__file__).resolve().parents[1]
        c = json.loads((root/"data/catalog.json").read_text())
        result = build_plan("test", c, demo=True)
        result["scenes"][0]["segment_id"] = "not-real"
        with patch("planner.chat_json", return_value=result):
            with self.assertRaises(ModelError) as caught:
                build_plan("test", c)
            self.assertEqual(caught.exception.code, "invalid_model_output")

    def test_strict_schema_sent_when_supported(self):
        model = {"id":"test:free","pricing":{"prompt":"0","completion":"0"},"supported_parameters":["structured_outputs"]}
        with patch("model_client.settings", return_value=("example","test:free",10)), patch("model_client.request_json", side_effect=[{"data":[model]}, {"choices":[{"finish_reason":"stop","message":{"content":'{"schema_version":"1.0"}'}}]}]) as request:
            schema={"type":"object","properties":{},"additionalProperties":False}
            self.assertEqual(chat_json("system", {}, schema=schema)["schema_version"], "1.0")
            body=request.call_args.args[3]
            self.assertEqual(body["response_format"]["type"],"json_schema")
            self.assertTrue(body["response_format"]["json_schema"]["strict"])
            self.assertNotIn("models",body)  # Нет списка fallback-моделей.

    def test_no_completion_for_nonfree_metadata(self):
        with patch("model_client.settings", return_value=("example", "test:free", 10)), patch("model_client.request_json", return_value={"data":[]}) as request:
            with self.assertRaises(ModelError):
                chat_json("system", {})
            self.assertEqual(request.call_count, 1)


class DeadlineTests(unittest.TestCase):
    def test_keepalive_stream_cannot_exceed_total_timeout(self):
        from model_client import read_until
        import time as _time

        class Endless:
            def read(self, n):
                return b" "  # keepalive-пробелы без конца

        with self.assertRaises(TimeoutError):
            read_until(Endless(), _time.monotonic() + 0.05)

    def test_reads_full_body(self):
        from model_client import read_until
        import io, time as _time
        self.assertEqual(read_until(io.BytesIO(b'{"a": 1}'), _time.monotonic() + 5), b'{"a": 1}')


class ProviderErrorTests(unittest.TestCase):
    def test_only_explicitly_temporary_429_is_retried_and_text_is_private(self):
        from model_client import request_json
        from io import BytesIO
        from urllib.error import HTTPError

        for reason, retryable in (("upstream rate limited", True), ("free-models-per-day", False),
                                  ("rate limited", False), ("upstream daily quota", False)):
            with self.subTest(reason=reason):
                body = json.dumps({"error": {"message": f"{reason}: provider-private"}}).encode()
                error = HTTPError("https://openrouter.ai/api/v1/chat/completions", 429,
                                  "Too Many Requests", {"Retry-After": "2"}, BytesIO(body))
                with patch("model_client.urllib.request.build_opener") as opener:
                    opener.return_value.open.side_effect = error
                    with self.assertRaises(ModelError) as caught:
                        request_json("/chat/completions", "example", 10, {})
                self.assertEqual(caught.exception.retryable, retryable)
                self.assertEqual(caught.exception.retry_after_seconds, 2 if retryable else None)
                self.assertNotIn("provider-private", str(caught.exception))


class TruncationTests(unittest.TestCase):
    def test_length_keeps_partial_and_usage(self):
        model = {"id": "test:free", "pricing": {"prompt": "0", "completion": "0"}}
        cut = {"choices": [{"finish_reason": "length", "message": {"content": '{"schema'}}],
               "usage": {"completion_tokens": 10, "completion_tokens_details": {"reasoning_tokens": 9}}}
        with patch("model_client.settings", return_value=("example", "test:free", 10)), \
             patch("model_client.request_json", side_effect=[{"data": [model]}, cut]):
            with self.assertRaises(ModelError) as ctx:
                chat_json("system", {}, max_tokens=10)
        self.assertEqual(ctx.exception.partial, '{"schema')
        self.assertIn("рассуждения: 9", str(ctx.exception))


class StandaloneRetryTest(unittest.TestCase):
    @patch("model_client.time.sleep")
    @patch("model_client.settings", return_value=("example", "test:free", 120))
    @patch("model_client.request_json")
    def test_transient_only(self, request, settings, sleep):
        models = {"data": [{"id": "test:free", "pricing": {"prompt": "0", "completion": "0"}}]}
        reply = {"choices": [{"message": {"content": "{}"}}]}
        request.side_effect = [models, ModelError("503", retryable=True), reply]
        self.assertEqual(chat_json("test", {}), {})
        sleep.assert_called_once()
        self.assertLess(request.call_args.args[2], 120)
        for error in (ModelError("timeout", code="model_timeout"), ModelError("429"),
                      ModelError("503", retryable=True, retry_after_seconds=200)):
            request.side_effect = [models, error]
            with self.assertRaises(ModelError):
                chat_json("test", {})
