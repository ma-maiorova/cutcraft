"""Целевые интерфейсы final-2. Только типы/сигнатуры, без реализации.
Роли могут сохранить возвращаемый dict формата 1.0; runtime передаётся явно.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import ContextManager, Literal, Protocol

Stage = Literal['input','plan','plan_check','review','revise','revision_check','finish']
RequestKind = Literal['chat','model_metadata']

class RunBudgetExceeded(RuntimeError):
    """Бюджет исчерпан. Код для итогового статуса — budget_exceeded."""
    code = "budget_exceeded"

@dataclass(frozen=True)
class AttemptTicket:
    request_id: str
    call_id: str | None
    stage: Stage
    iteration: int | None
    kind: RequestKind
    attempt: int
    timeout_seconds: float

class MetricsSink(Protocol):
    def __call__(self, kind: Literal['chat','model_metadata','stage'], record: dict) -> None:
        """Синхронно сохраняет запись по контракту metrics, без повторного API-вызова."""
        ...

class RunContext(Protocol):
    """Создаётся для одного запуска. Для кеша метаданных поддерживает weakref."""
    run_id: str
    def stage_scope(self, stage: Stage, iteration: int | None) -> ContextManager['RunContext']:
        """Создаёт span, передаёт ту же квоту, записывает конец и исход при выходе."""
        ...
    def remaining_seconds(self) -> float:
        """Неотрицательный остаток общего monotonic deadline."""
        ...
    def begin_attempt(self, kind: RequestKind, call_id: str | None,
                      attempt: int, requested_timeout_seconds: float) -> AttemptTicket:
        """Проверяет/атомарно резервирует бюджет ДО HTTP; текущие stage/iteration берёт из scope."""
        ...
    def finish_attempt(self, ticket: AttemptTicket, record: dict) -> None:
        """Ровно раз сохраняет outcome и известный usage; формат call/http_request."""
        ...
    def retry_delay(self, call_id: str, attempt: int,
                    retry_after_seconds: float | None) -> float:
        """Возвращает ограниченную паузу; не спит и не списывает слот следующей попытки."""
        ...
