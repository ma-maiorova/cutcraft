"""Контекст одного запуска: общий срок, лимиты запросов и повторов, этапы, записи попыток.

Интерфейс — runtime_protocols.py. Политику повторов решает общий клиент model_client.py: контекст
до HTTP-запроса проверяет и резервирует бюджет, выдаёт таймаут попытки и ровно один раз сохраняет её исход.
Записи уходят в MetricsSink синхронно; по умолчанию это JsonlMetrics в папке metrics/ запуска.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from contracts import ContractError, number
from runtime_protocols import AttemptTicket, RunBudgetExceeded

STAGES = ("input", "plan", "plan_check", "review", "revise", "revision_check", "finish")
KINDS = ("chat", "model_metadata")
METRIC_FILES = {"chat": "calls.jsonl", "model_metadata": "http_requests.jsonl", "stage": "stages.jsonl"}
ERROR_CODES = ("budget_exceeded", "model_unavailable", "model_timeout", "invalid_model_output",
               "invalid_input", "internal_error")
DEFAULT_RETRY_DELAY = 2.0  # если провайдер не прислал Retry-After
MAX_RETRY_DELAY = 30.0  # дольше ждать внутри запуска на 300 с нет смысла
MAX_METADATA_REQUESTS = 2  # каталог моделей клиент кеширует на запуск, обычно запрос один


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Limits:
    """Лимиты запуска. Поля и допустимые значения — limits из experiment-manifest."""
    max_revisions: int = 1
    max_model_attempts: int = 6  # 4 вызова цикла + 2 повтора
    max_retries_per_run: int = 2
    max_retries_per_call: int = 1
    execution_timeout_seconds: float = 300
    request_timeout_seconds: float = 120

    def __post_init__(self):
        from evaluation import validate_limits
        validate_limits(asdict(self), "limits")

    def as_dict(self):
        return asdict(self)


class MetricsWriteError(RuntimeError):
    """Запись метрик не сохранилась. Запуск завершается с internal_error."""
    code = "internal_error"


def error_code(exc, stage=None):
    """Код итогового статуса по исключению.

    Коды клиента и контекста сохраняются как есть. ContractError на входе — ошибка входных данных,
    на проверках кодом после ролей — ответ модели не прошёл контракт. Остальное — internal_error."""
    if exc is None:
        return None
    if isinstance(exc, RunBudgetExceeded):
        return "budget_exceeded"
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code in ERROR_CODES:
        return code
    if isinstance(exc, ContractError):
        return "invalid_model_output" if stage in ("plan_check", "revision_check") else "invalid_input"
    if stage == "input" and isinstance(exc, (ValueError, FileNotFoundError)):
        return "invalid_input"
    return "internal_error"


class JsonlMetrics:
    """MetricsSink: дописывает запись строкой JSON в metrics/<файл вида>.jsonl и сразу сбрасывает на диск."""

    def __init__(self, folder):
        self.folder = Path(folder)

    def __call__(self, kind, record):
        line = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
        self.folder.mkdir(parents=True, exist_ok=True)
        with open(self.folder / METRIC_FILES[kind], "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())


def read_metrics(folder, kind):
    path = Path(folder) / METRIC_FILES[kind]
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class RunContext:
    """Один объект на запуск, общий для монтажёра и критика. Этапы открывает оркестратор.

    Обычный класс без __slots__: клиент вешает на него weakref для кеша каталога моделей.
    Бюджет резервируется под замком, поэтому проверка и списание попытки атомарны."""

    def __init__(self, run_id, sink, limits=None, *, clock=None):
        self.run_id = run_id
        self.limits = limits or Limits()
        self._sink = sink
        self._clock = clock or time.monotonic
        self.started = self._clock()
        self._deadline = self.started + self.limits.execution_timeout_seconds
        self._lock = threading.RLock()
        self._scope = None
        self._open = {}
        self._calls = {}  # call_id -> номер последней попытки
        self._requests = 0
        self.model_attempts = 0
        self.retries = 0
        self.metadata_requests = 0
        self.metrics_failed = False
        self._usage = {"known": 0, "unknown": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                       "reasoning_tokens": 0, "reasoning_unknown": 0}

    # --- срок ---------------------------------------------------------------------------

    def remaining_seconds(self):
        return max(0.0, self._deadline - self._clock())

    # --- этапы --------------------------------------------------------------------------

    @contextlib.contextmanager
    def stage_scope(self, stage, iteration):
        if stage not in STAGES:
            raise ValueError(f"Неизвестный этап {stage}")
        with self._lock:
            if self._scope is not None:
                raise RuntimeError("Этапы запуска не вкладываются друг в друга")
            self._scope = (stage, iteration)
            attempts_before = self.model_attempts
        started_at, started = utc_now(), self._clock()
        failure = None
        try:
            yield self
        except BaseException as exc:
            failure = exc
            raise
        finally:
            with self._lock:
                self._scope = None
                attempts = self.model_attempts - attempts_before
            record = {"run_id": self.run_id, "span_id": f"{stage}_{iteration}",
                      "offset_ms": round((started - self.started) * 1000, 1), "stage": stage, "iteration": iteration, "started_at": started_at,
                      "finished_at": utc_now(), "duration_ms": round((self._clock() - started) * 1000, 1),
                      "outcome": "error" if failure is not None else "success",
                      "error_code": error_code(failure, stage), "model_attempts": attempts}
            # Если этап уже падает, сбой записи не должен подменить исходную ошибку.
            self._emit("stage", record, raise_errors=failure is None)

    # --- попытки ------------------------------------------------------------------------

    def begin_attempt(self, kind, call_id, attempt, requested_timeout_seconds):
        if kind not in KINDS:
            raise ValueError(f"Неизвестный вид запроса {kind}")
        if type(attempt) is not int or attempt < 1:
            raise ValueError("Номер попытки начинается с 1")
        if not number(requested_timeout_seconds) or requested_timeout_seconds <= 0:
            raise ValueError("Нужен положительный таймаут")
        with self._lock:
            if self._scope is None:
                raise RuntimeError("Запрос к модели вне этапа запуска")
            remaining = self.remaining_seconds()
            if remaining <= 0:
                raise RunBudgetExceeded("Исчерпан общий срок выполнения")
            if kind == "chat":
                if not isinstance(call_id, str) or not call_id:
                    raise ValueError("Нужен call_id")
                if attempt != self._calls.get(call_id, 0) + 1:
                    raise ValueError("Попытки одного вызова идут по порядку")
                self._check_attempt(attempt)
                self._calls[call_id] = attempt
                self.model_attempts += 1
                self.retries += attempt > 1
            else:
                if call_id is not None or attempt != 1:
                    raise ValueError("Запрос каталога моделей не повторяется и не относится к вызову")
                if self.metadata_requests >= MAX_METADATA_REQUESTS:
                    raise RunBudgetExceeded("Исчерпан лимит запросов каталога моделей")
                self.metadata_requests += 1
            self._requests += 1
            stage, iteration = self._scope
            ticket = AttemptTicket(f"req-{self._requests:02d}", call_id, stage, iteration, kind, attempt,
                                   min(float(requested_timeout_seconds), float(self.limits.request_timeout_seconds),
                                       remaining))
            self._open[ticket.request_id] = ticket
            return ticket

    def _check_attempt(self, attempt):
        if attempt - 1 > self.limits.max_retries_per_call:
            raise RunBudgetExceeded("Исчерпан лимит повторов одного вызова")
        if attempt > 1 and self.retries >= self.limits.max_retries_per_run:
            raise RunBudgetExceeded("Исчерпан лимит повторов запуска")
        if self.model_attempts >= self.limits.max_model_attempts:
            raise RunBudgetExceeded("Исчерпан лимит запросов к моделям")

    def finish_attempt(self, ticket, record):
        with self._lock:
            if self._open.get(ticket.request_id) is not ticket:
                raise RuntimeError("Попытка уже завершена или не начиналась")
            del self._open[ticket.request_id]
        if not isinstance(record, dict):
            raise ValueError("Запись попытки должна быть объектом")
        # Поля резервирования берутся из билета: метрики совпадают с тем, что списано из бюджета.
        own = {"run_id": self.run_id, "request_id": ticket.request_id, "kind": ticket.kind,
               "stage": ticket.stage, "iteration": ticket.iteration, "timeout_seconds": ticket.timeout_seconds}
        if ticket.kind == "chat":
            own.update(call_id=ticket.call_id, attempt=ticket.attempt)
        full = {**record, **own, "finished_at": utc_now()}
        if ticket.kind == "chat":
            self._count_usage(full)
        self._emit(ticket.kind, full, raise_errors=True)

    def retry_delay(self, call_id, attempt, retry_after_seconds):
        """Пауза перед попыткой attempt + 1. Не спит и не списывает слот. Если лимиты повтор уже
        не пропустят, сразу RunBudgetExceeded: клиент не будет ждать впустую."""
        with self._lock:
            if self._calls.get(call_id) != attempt:
                raise ValueError("Повтор относится к последней попытке вызова")
            self._check_attempt(attempt + 1)
        delay = retry_after_seconds if number(retry_after_seconds) and retry_after_seconds >= 0 else DEFAULT_RETRY_DELAY
        return float(min(delay, MAX_RETRY_DELAY))

    # --- итоги --------------------------------------------------------------------------

    def _count_usage(self, record):
        usage = self._usage
        with self._lock:
            if type(record.get("total_tokens")) is int:
                usage["known"] += 1
                for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    usage[key] += record.get(key) or 0
            else:
                usage["unknown"] += 1
            if type(record.get("reasoning_tokens")) is int:
                usage["reasoning_tokens"] += record["reasoning_tokens"]
            else:
                usage["reasoning_unknown"] += 1

    def summary(self):
        """Счётчики для run.json. Неизвестный usage не считается нулём: суммы — только по известным
        попыткам, при tokens_complete = false это нижняя граница."""
        with self._lock:
            u = dict(self._usage)
            return {"model_attempts": self.model_attempts, "retries": self.retries,
                    "metadata_requests": self.metadata_requests,
                    "attempts_with_usage": u["known"], "attempts_without_usage": u["unknown"],
                    "prompt_tokens": u["prompt_tokens"], "completion_tokens": u["completion_tokens"],
                    "total_tokens": u["total_tokens"], "tokens_complete": u["unknown"] == 0,
                    "reasoning_tokens": u["reasoning_tokens"], "attempts_without_reasoning": u["reasoning_unknown"],
                    "metrics_complete": not self.metrics_failed}

    def _emit(self, kind, record, *, raise_errors):
        try:
            self._sink(kind, record)
        except Exception:
            self.metrics_failed = True
            if raise_errors:
                raise MetricsWriteError("Не удалось сохранить метрики запуска") from None
