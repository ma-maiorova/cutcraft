"""Общий минимальный клиент OpenRouter. Только бесплатные ID; без платного fallback."""
from __future__ import annotations

import base64
import json
import os
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import urllib.error
import urllib.request
from pathlib import Path
from uuid import uuid4
from weakref import ref

from contracts import ContractError

from runtime_protocols import RunBudgetExceeded, RunContext

ROOT = Path(__file__).resolve().parent
API = "https://openrouter.ai/api/v1"

class ModelError(RuntimeError):
    """Безопасное сообщение для отчёта. partial и usage остаются внутри клиента."""
    def __init__(self, message, *, code="model_unavailable", partial=None, usage=None,
                 retryable=False, retry_after_seconds=None):
        super().__init__(message)
        self.code = code
        self.partial = partial
        self.usage = usage
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


class InvalidModelOutput(ModelError, ContractError):
    """JSON разобран, но результат роли нарушает её контракт."""
    def __init__(self, message):
        super().__init__(message, code="invalid_model_output")


# Индекс по идентичности: даже два равных по значениям контекста имеют разные кеши.
_metadata_by_run: dict[int, tuple] = {}


def load_environment(path=None):
    path = Path(path) if path is not None else ROOT / ".env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in (chr(34), chr(39)):
            value = value[1:-1]
        if key in {"OPENROUTER_API_KEY", "OPENROUTER_BASE_URL", "TEXT_MODEL_NAME", "VISION_MODEL_NAME", "OPENROUTER_FREE_ONLY", "MODEL_TIMEOUT_SECONDS"}:
            os.environ.setdefault(key, value)


def settings(model_env):
    load_environment()
    if os.getenv("OPENROUTER_BASE_URL", API).rstrip("/") != API:
        raise ModelError("Разрешён только официальный API OpenRouter")
    if os.getenv("OPENROUTER_FREE_ONLY", "true").lower() != "true":
        raise ModelError("В CutCraft разрешён только бесплатный режим")
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not key:
        raise ModelError("Заполни OPENROUTER_API_KEY в локальном .env")
    model = os.getenv(model_env, "").strip()
    if not model.endswith(":free"):
        raise ModelError(f"{model_env} должен содержать точный ID бесплатной модели :free")
    try:
        timeout = float(os.getenv("MODEL_TIMEOUT_SECONDS", "60"))
        if not 1 <= timeout <= 120:
            raise ValueError()
    except ValueError:
        raise ModelError("MODEL_TIMEOUT_SECONDS должен быть от 1 до 120") from None
    return key, model, timeout


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Не передавать Authorization на другой адрес.


def _set_read_timeout(response, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    if sock is not None:
        sock.settimeout(remaining)


def read_until(response, deadline):
    """Обновляет таймаут для каждого чтения, включая keepalive."""
    read = getattr(response, "read1", response.read)
    chunks = []
    while True:
        _set_read_timeout(response, deadline)
        chunk = read(8192)
        if time.monotonic() >= deadline:
            raise TimeoutError()
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _retry_after(headers):
    value = headers.get("Retry-After", "").strip()
    if not value:
        return None
    try:
        if value.isascii() and value.isdigit():
            return float(int(value))
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _provider_error(status, envelope, headers):
    error = envelope.get("error")
    error = error if isinstance(error, dict) else {}
    metadata = error.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    # Текст провайдера используется только для классификации и никогда не выводится.
    reason = f"{error.get('message', '')} {metadata.get('raw', '')}".lower()
    quota = any(marker in reason for marker in ("per-day", "per day", "daily", "quota"))
    transient = any(marker in reason for marker in (
        "upstream", "temporarily", "overloaded", "too many concurrent", "per-minute", "per minute",
    ))
    retryable = isinstance(status, int) and (
        500 <= status <= 599 or status == 429 and transient and not quota
    )
    hint = {
        401: "проверь ключ",
        402: "модель недоступна на бесплатном маршруте",
        403: "проверь права доступа",
        429: "достигнут лимит запросов",
    }.get(status, "модель или провайдер недоступны")
    prefix = f"OpenRouter HTTP {status}" if isinstance(status, int) else "Ошибка OpenRouter"
    return ModelError(f"{prefix}: {hint}", usage=envelope.get("usage"), retryable=retryable,
                      retry_after_seconds=_retry_after(headers) if retryable else None)


def request_json(path, key, timeout, payload=None, *, on_status=None):
    data = payload if isinstance(payload, bytes) else (
        None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    )
    req = urllib.request.Request(API + path, data=data, headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    deadline = time.monotonic() + timeout
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=timeout) as response:
            if on_status is not None:
                on_status(response.status)
            return json.loads(read_until(response, deadline))
    except urllib.error.HTTPError as exc:
        with exc:
            if on_status is not None:
                on_status(exc.code)
            try:
                _set_read_timeout(exc.fp, deadline)
                read = getattr(exc, "read1", exc.read)
                envelope = json.loads(read(4096))
            except (OSError, ValueError, TypeError):
                envelope = {}
            raise _provider_error(exc.code, envelope if isinstance(envelope, dict) else {}, exc.headers or {}) from None
    except (urllib.error.URLError, OSError) as exc:
        cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(cause, TimeoutError):
            raise ModelError("Не получен ответ OpenRouter в пределах времени", code="model_timeout") from None
        raise ModelError("Не удалось подключиться к OpenRouter") from None
    except (ValueError, TypeError):
        raise ModelError("OpenRouter вернул некорректный JSON", code="invalid_model_output") from None


def check_free_model(models, model, *, vision=False):
    found = next((m for m in models if m.get("id") == model), None)
    if not found or not model.endswith(":free"):
        raise ModelError("Выбранная бесплатная модель отсутствует в актуальном каталоге")
    pricing = found.get("pricing")
    try:
        if not isinstance(pricing, dict):
            raise ValueError()
        if any(float(pricing.get(k, "1")) != 0 for k in ("prompt", "completion")):
            raise ValueError()
        if any(float(pricing.get(k, "0")) != 0 for k in ("request", "image", "web_search", "internal_reasoning")):
            raise ValueError()
    except (ValueError, TypeError):
        raise ModelError("Нулевая стоимость модели не подтверждена; запрос отменён") from None
    architecture = found.get("architecture")
    modalities = architecture.get("input_modalities") if isinstance(architecture, dict) else None
    if vision and (not isinstance(modalities, list) or "image" not in modalities):
        raise ModelError("Выбранная модель не принимает изображения")
    return found


def user_content(payload, images=None):
    """Текст задания; при наличии кадров — части image_url с base64 data URL (схема OpenRouter)."""
    text = json.dumps(payload, ensure_ascii=False)
    if not images:
        return text
    parts = [{"type": "text", "text": text}]
    for image in images:
        parts.append({"type": "text", "text": image["label"]})
        encoded = base64.b64encode(image["data"]).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:{image['mime']};base64,{encoded}"}})
    return parts


def _model_metadata(response):
    if not isinstance(response, dict) or not isinstance(response.get("data"), list):
        raise ModelError("OpenRouter вернул некорректный каталог моделей", code="invalid_model_output")
    if any(not isinstance(model, dict) for model in response["data"]):
        raise ModelError("OpenRouter вернул некорректный каталог моделей", code="invalid_model_output")
    return response["data"]


def _usage_fields(usage):
    def count(container, key):
        value = container.get(key) if isinstance(container, dict) else None
        return value if type(value) is int and value >= 0 else None

    details = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
    prompt = count(usage, "prompt_tokens")
    completion = count(usage, "completion_tokens")
    total = count(usage, "total_tokens")
    reasoning = count(details, "reasoning_tokens")
    if prompt is not None and completion is not None and total != prompt + completion:
        total = None
    if reasoning is not None and completion is not None and reasoning > completion:
        reasoning = None
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total,
            "reasoning_tokens": reasoning, "usage_available": None not in (prompt, completion, total)}


def _completion(response, max_tokens):
    if isinstance(response, dict) and response.get("error"):
        raise ModelError("OpenRouter сообщил об ошибке модели")
    try:
        choice = response["choices"][0]
        if choice.get("finish_reason") == "length":
            usage = response.get("usage")
            reasoning_tokens = _usage_fields(usage)["reasoning_tokens"]
            partial = (choice.get("message") or {}).get("content")
            partial = partial if isinstance(partial, str) else ""
            reasoning_note = reasoning_tokens if reasoning_tokens is not None else "нет данных"
            raise ModelError(
                f"Ответ модели обрезан лимитом max_tokens={max_tokens} (рассуждения: {reasoning_note} токенов, "
                f"текст ответа: {len(partial)} символов)",
                code="invalid_model_output", partial=partial, usage=usage,
            )
        text = choice["message"]["content"]
        if not isinstance(text, str):
            raise ValueError()
        text = text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        obj = json.loads(text)
        if not isinstance(obj, dict):
            raise ValueError()
        return obj
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        raise ModelError("Модель не вернула JSON-объект нужного формата", code="invalid_model_output") from None


def _attempt(runtime, kind, call_id, attempt, key, model, timeout, *, body=None, max_tokens=0):
    metadata = kind == "model_metadata"
    ticket = runtime.begin_attempt(kind, call_id, attempt, timeout)
    started_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    started = time.monotonic()
    record = {"started_at": started_at, "outcome": "error", "error_code": "internal_error"}
    if metadata:
        record.update(request_id=ticket.request_id, kind=kind, http_status=None)
    else:
        record.update(call_id=ticket.call_id, stage=ticket.stage, iteration=ticket.iteration,
                      attempt=ticket.attempt, requested_model=model, actual_model=None)
        record.update(_usage_fields(None))

    def capture_status(status):
        if metadata:
            record["http_status"] = status

    try:
        path = "/models" if metadata else "/chat/completions"
        args = (path, key, ticket.timeout_seconds) if metadata else (path, key, ticket.timeout_seconds, body)
        response = request_json(*args, on_status=capture_status)
        if not metadata and isinstance(response, dict):
            actual_model = response.get("model")
            record["actual_model"] = actual_model if isinstance(actual_model, str) and actual_model.strip() else None
            record.update(_usage_fields(response.get("usage")))
        result = _model_metadata(response) if metadata else _completion(response, max_tokens)
        if runtime.remaining_seconds() <= 0:
            raise RunBudgetExceeded("Исчерпан общий срок выполнения")
        record.update(outcome="success", error_code=None)
        return result
    except RunBudgetExceeded:
        record["error_code"] = "budget_exceeded"
        raise
    except ModelError as exc:
        if not metadata and exc.usage is not None:
            record.update(_usage_fields(exc.usage))
        if runtime.remaining_seconds() <= 0:
            record["error_code"] = "budget_exceeded"
            raise RunBudgetExceeded("Исчерпан общий срок выполнения") from None
        record["error_code"] = exc.code
        if not metadata and exc.code == "invalid_model_output":
            record["outcome"] = "invalid_output"
        raise
    finally:
        record["duration_ms"] = (time.monotonic() - started) * 1000
        try:
            runtime.finish_attempt(ticket, record)
        except Exception:
            raise ModelError("Не удалось сохранить метрики вызова", code="internal_error") from None


def _models_for_run(runtime, key, model, timeout):
    if runtime is None:
        return _model_metadata(request_json("/models", key, timeout))
    identity = id(runtime)
    cached = _metadata_by_run.get(identity)
    if cached is not None and cached[0]() is runtime:
        return cached[1]
    models = _attempt(runtime, "model_metadata", None, 1, key, model, timeout)

    def discard(reference):
        entry = _metadata_by_run.get(identity)
        if entry is not None and entry[0] is reference:
            del _metadata_by_run[identity]

    try:
        _metadata_by_run[identity] = (ref(runtime, discard), models)
    except TypeError:  # Контекст без поддержки weakref остаётся рабочим без кеша.
        pass
    return models


def chat_json(system, payload, *, model_env="TEXT_MODEL_NAME", vision=False, schema=None,
              schema_name="cutcraft_plan", images=None, max_tokens=2200, reasoning=None,
              runtime: RunContext | None = None):
    if images and not vision:
        raise ModelError("Изображения требуют мультимодальной модели", code="invalid_input")
    key, model, timeout = settings(model_env)
    content = user_content(payload, images)
    found = check_free_model(_models_for_run(runtime, key, model, timeout), model, vision=vision)
    body = {"model": model, "messages": [{"role": "system", "content": system},
                                       {"role": "user", "content": content}],
            "max_tokens": max_tokens, "temperature": 0.2}
    if reasoning:
        body["reasoning"] = {**reasoning, "exclude": True}
    supported = found.get("supported_parameters") or []
    if schema is not None and "structured_outputs" in supported:
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": schema_name, "strict": True, "schema": schema}}
    elif "response_format" in supported:
        body["response_format"] = {"type": "json_object"}
    if runtime is None:
        # Standalone web jobs have no RunContext. Share one timeout across both attempts.
        deadline = time.monotonic() + timeout
        try:
            response = request_json("/chat/completions", key, timeout, body)
        except ModelError as exc:
            delay = exc.retry_after_seconds if exc.retry_after_seconds is not None else 1.5
            if not exc.retryable or time.monotonic() + delay >= deadline:
                raise
            time.sleep(delay)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            response = request_json("/chat/completions", key, remaining, body)
        return _completion(response, max_tokens)

    body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    call_id = uuid4().hex
    try:
        return _attempt(runtime, "chat", call_id, 1, key, model, timeout, body=body, max_tokens=max_tokens)
    except ModelError as exc:
        if not exc.retryable:
            raise
        delay = runtime.retry_delay(call_id, 1, exc.retry_after_seconds)
        if delay >= runtime.remaining_seconds():
            raise RunBudgetExceeded("Повтор не помещается в общий срок выполнения") from None
        time.sleep(delay)
        if runtime.remaining_seconds() <= 0:
            raise RunBudgetExceeded("Исчерпан общий срок выполнения") from None
    return _attempt(runtime, "chat", call_id, 2, key, model, timeout, body=body, max_tokens=max_tokens)
