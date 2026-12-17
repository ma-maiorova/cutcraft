"""RunContext отдельно от цикла: срок, лимиты, билеты попыток, записи метрик и коды ошибок."""
import gc
import tempfile
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch

from contracts import ContractError
from model_client import ModelError, chat_json
from run_context import (MAX_RETRY_DELAY, JsonlMetrics, Limits, MetricsWriteError, RunContext, error_code,
                         read_metrics)
from runtime_protocols import RunBudgetExceeded

MODEL = {"id": "test:free", "pricing": {"prompt": "0", "completion": "0"},
         "architecture": {"input_modalities": ["text", "image"]}}
COMPLETION = {"model": "actual:free", "choices": [{"message": {"content": '{"ok": true}'}}],
              "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Sink:
    def __init__(self):
        self.records = []

    def __call__(self, kind, record):
        self.records.append((kind, record))


class RunContextTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.sink = Clock(), Sink()

    def context(self, **limits):
        return RunContext("run_test", self.sink, Limits(**limits), clock=self.clock)

    def test_limits_follow_manifest_ranges(self):
        Limits()
        for bad in ({"max_revisions": 2}, {"max_model_attempts": 7}, {"max_retries_per_run": 3},
                    {"max_retries_per_call": 2}, {"execution_timeout_seconds": 301}, {"request_timeout_seconds": 0}):
            with self.assertRaises(ContractError):
                Limits(**bad)

    def test_attempt_needs_stage_and_reserves_before_http(self):
        ctx = self.context(max_model_attempts=2)
        with self.assertRaises(RuntimeError):
            ctx.begin_attempt("chat", "c1", 1, 60)
        with ctx.stage_scope("plan", 0):
            first = ctx.begin_attempt("chat", "c1", 1, 60)
            second = ctx.begin_attempt("chat", "c2", 1, 60)
            with self.assertRaises(RunBudgetExceeded):
                ctx.begin_attempt("chat", "c3", 1, 60)
        self.assertEqual((first.stage, first.iteration, first.kind, first.call_id), ("plan", 0, "chat", "c1"))
        self.assertNotEqual(first.request_id, second.request_id)
        self.assertEqual(ctx.model_attempts, 2)

    def test_timeout_is_capped_by_limit_and_remaining_time(self):
        ctx = self.context(execution_timeout_seconds=100, request_timeout_seconds=50)
        with ctx.stage_scope("review", 0):
            self.assertEqual(ctx.begin_attempt("chat", "a", 1, 120).timeout_seconds, 50)
            self.clock.now += 80
            self.assertEqual(ctx.begin_attempt("chat", "b", 1, 120).timeout_seconds, 20)
            self.clock.now += 25
            self.assertEqual(ctx.remaining_seconds(), 0)
            with self.assertRaises(RunBudgetExceeded):
                ctx.begin_attempt("chat", "c", 1, 120)

    def test_retry_limits_per_call_and_per_run(self):
        ctx = self.context(max_retries_per_run=1)
        with ctx.stage_scope("plan", 0):
            ctx.begin_attempt("chat", "a", 1, 60)
            self.assertEqual(ctx.retry_delay("a", 1, None), 2.0)
            ctx.begin_attempt("chat", "a", 2, 60)
            with self.assertRaises(RunBudgetExceeded):  # второй повтор того же вызова
                ctx.retry_delay("a", 2, None)
            ctx.begin_attempt("chat", "b", 1, 60)
            with self.assertRaises(RunBudgetExceeded):  # повтор запуска уже потрачен
                ctx.retry_delay("b", 1, 1)
            with self.assertRaises(ValueError):  # номера попыток по порядку
                ctx.begin_attempt("chat", "b", 3, 60)
        self.assertEqual(ctx.retries, 1)

    def test_retry_delay_is_bounded_and_does_not_reserve(self):
        ctx = self.context()
        with ctx.stage_scope("plan", 0):
            ctx.begin_attempt("chat", "a", 1, 60)
            self.assertEqual(ctx.retry_delay("a", 1, 600), MAX_RETRY_DELAY)
            self.assertEqual(ctx.retry_delay("a", 1, 3), 3.0)
            self.assertEqual(ctx.retry_delay("a", 1, -1), 2.0)
        self.assertEqual((ctx.model_attempts, ctx.retries), (1, 0))

    def test_finish_exactly_once_with_ticket_fields(self):
        ctx = self.context()
        with ctx.stage_scope("revise", 1):
            ticket = ctx.begin_attempt("chat", "a", 1, 60)
        ctx.finish_attempt(ticket, {"stage": "plan", "outcome": "success", "usage_available": True,
                                    "prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3,
                                    "reasoning_tokens": None})
        with self.assertRaises(RuntimeError):
            ctx.finish_attempt(ticket, {"outcome": "success"})
        kind, record = self.sink.records[-1]
        self.assertEqual(kind, "chat")
        self.assertEqual((record["stage"], record["iteration"], record["run_id"]), ("revise", 1, "run_test"))
        summary = ctx.summary()
        self.assertEqual((summary["total_tokens"], summary["tokens_complete"], summary["attempts_without_reasoning"]),
                         (3, True, 1))

    def test_unknown_usage_is_not_zero(self):
        ctx = self.context()
        with ctx.stage_scope("review", 0):
            a = ctx.begin_attempt("chat", "a", 1, 60)
            b = ctx.begin_attempt("chat", "b", 1, 60)
        ctx.finish_attempt(a, {"outcome": "success", "usage_available": True, "prompt_tokens": 7,
                               "completion_tokens": 3, "total_tokens": 10, "reasoning_tokens": 1})
        ctx.finish_attempt(b, {"outcome": "error", "usage_available": False, "prompt_tokens": None,
                               "completion_tokens": None, "total_tokens": None, "reasoning_tokens": None})
        summary = ctx.summary()
        self.assertEqual((summary["total_tokens"], summary["attempts_without_usage"]), (10, 1))
        self.assertFalse(summary["tokens_complete"])

    def test_stage_records_interval_and_error_code(self):
        ctx = self.context()
        with ctx.stage_scope("input", None):
            self.clock.now += 1.5
        with self.assertRaises(ContractError):
            with ctx.stage_scope("plan_check", 0):
                raise ContractError("плохой план")
        with self.assertRaises(RuntimeError):
            with ctx.stage_scope("plan", 0):
                with ctx.stage_scope("review", 0):
                    pass
        stages = [r for k, r in self.sink.records if k == "stage"]
        self.assertEqual(stages[0]["duration_ms"], 1500.0)
        self.assertEqual((stages[1]["outcome"], stages[1]["error_code"]), ("error", "invalid_model_output"))
        with self.assertRaises(ValueError):
            with ctx.stage_scope("controlled_defect", 0):
                pass

    def test_metrics_failure(self):
        def broken(kind, record):
            raise OSError("disk full")
        ctx = RunContext("run_test", broken, clock=self.clock)
        with self.assertRaises(MetricsWriteError):
            with ctx.stage_scope("input", None):
                pass
        # Если этап уже падает, сбой записи не подменяет исходную ошибку.
        with self.assertRaises(KeyError):
            with ctx.stage_scope("plan", 0):
                raise KeyError("исходная")
        self.assertFalse(ctx.summary()["metrics_complete"])

    def test_weakref_for_model_cache(self):
        ctx = self.context()
        reference = weakref.ref(ctx)
        del ctx
        gc.collect()
        self.assertIsNone(reference())

    def test_error_codes(self):
        self.assertEqual(error_code(RunBudgetExceeded("x")), "budget_exceeded")
        self.assertEqual(error_code(ModelError("x", code="model_timeout")), "model_timeout")
        self.assertEqual(error_code(ContractError("x"), "input"), "invalid_input")
        self.assertEqual(error_code(ContractError("x"), "revision_check"), "invalid_model_output")
        self.assertEqual(error_code(FileNotFoundError("x"), "input"), "invalid_input")
        self.assertEqual(error_code(KeyError("x"), "plan"), "internal_error")


class SharedClientTests(unittest.TestCase):
    """Общий клиент Марины с настоящим контекстом: те же сценарии, что с её двойником."""

    def setUp(self):
        patcher = patch("model_client.settings", return_value=("example", "test:free", 60))
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "metrics"

    def test_both_roles_share_metadata_and_files_get_records(self):
        ctx = RunContext("run_test", JsonlMetrics(self.folder))
        with patch("model_client.request_json", side_effect=[{"data": [MODEL]}, COMPLETION, COMPLETION]) as http:
            with ctx.stage_scope("plan", 0):
                self.assertEqual(chat_json("s", {"t": 1}, runtime=ctx), {"ok": True})
            with ctx.stage_scope("review", 0):
                self.assertEqual(chat_json("s", {"t": 1}, runtime=ctx, vision=True, model_env="VISION_MODEL_NAME"),
                                 {"ok": True})
        self.assertEqual(http.call_count, 3)
        calls = read_metrics(self.folder, "chat")
        self.assertEqual([(c["stage"], c["actual_model"], c["total_tokens"]) for c in calls],
                         [("plan", "actual:free", 15), ("review", "actual:free", 15)])
        self.assertEqual(len(read_metrics(self.folder, "model_metadata")), 1)
        self.assertEqual([r["stage"] for r in read_metrics(self.folder, "stage")], ["plan", "review"])

    def test_retry_after_is_used_once(self):
        ctx = RunContext("run_test", JsonlMetrics(self.folder))
        busy = ModelError("busy", retryable=True, retry_after_seconds=4)
        with patch("model_client.request_json", side_effect=[{"data": [MODEL]}, busy, COMPLETION]), \
             patch("model_client.time.sleep") as sleep:
            with ctx.stage_scope("plan", 0):
                chat_json("s", {"t": 1}, runtime=ctx)
        sleep.assert_called_once_with(4.0)
        calls = read_metrics(self.folder, "chat")
        self.assertEqual([c["attempt"] for c in calls], [1, 2])
        self.assertEqual(calls[0]["call_id"], calls[1]["call_id"])


if __name__ == "__main__":
    unittest.main()
