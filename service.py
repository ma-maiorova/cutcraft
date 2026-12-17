"""Сервис CutCraft: API /api/v1 и очередь запусков в одном процессе.

Запуски идут по одному в фоновом потоке через main.run. Состояние берётся из run.json папки запуска,
отчёт — из report.html той же папки. GET-запросы модели не вызывают, их вызывает только очередь.

  python3 service.py --demo                         фиксированные ответы ролей, без ключа
  python3 service.py                                живые модели, ключ и модели из .env
  Для доступа к интеграционному API извне задайте CUTCRAFT_ACCESS_CODE и адрес через --host.

Переменные окружения:
  CUTCRAFT_ACCESS_CODE       код доступа; обязателен, если сервис слушает не только localhost
  CUTCRAFT_SOURCES           папка с комплектами источников, по умолчанию data/sources
  CUTCRAFT_RUNS              папка запусков, по умолчанию output/service
  CUTCRAFT_QUEUE_LIMIT       сколько запусков может ждать в очереди, по умолчанию 2
  CUTCRAFT_DAILY_LIVE_RUNS   живых запусков в сутки (UTC), по умолчанию 20
  CUTCRAFT_DEMO=1            то же, что --demo
Маршруты и форматы — docs/API.md.
"""
import argparse
import hashlib
import hmac
import http.server
import json
import os
import queue
import socketserver
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

import main as orchestrator
from contracts import ContractError, validate_task
from model_client import ModelError, load_environment, settings
from run_context import Limits, utc_now
from scripts.source_bundle import MANIFEST, verify

ROOT = Path(__file__).resolve().parent
API = "/api/v1"
SESSION_COOKIE = "cutcraft_session"
MAX_BODY = 16 * 1024
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
REPORT_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


class ApiError(Exception):
    def __init__(self, status, code, message, headers=None):
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


@dataclass
class Config:
    demo: bool = False
    scripted: bool = False  # scripts/form_check.py: сценарные ответы вместо OpenRouter
    access_code: str = ""
    sources: Path = ROOT / "data/sources"
    runs: Path = ROOT / "output/service"
    queue_limit: int = 2
    daily_live_runs: int = 20
    limits: Limits = field(default_factory=Limits)


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def session_token(code):
    # Производный от кода: смена кода закрывает все сессии.
    return hmac.new(code.encode("utf-8"), b"cutcraft-session-1", hashlib.sha256).hexdigest()


def load_sources(folder):
    """Комплекты, прошедшие source_bundle.verify. Наружу — авторство, лицензия и ограничения, без путей и manifest."""
    found, problems = {}, []
    folder = Path(folder)
    for path in sorted(p for p in folder.iterdir() if (p / MANIFEST).is_file()) if folder.is_dir() else ():
        try:
            m, catalog, state = verify(path)
        except (ValueError, OSError) as exc:
            problems.append(f"{path.name}: {orchestrator.scrub(exc)}")
            continue
        public = {"source_id": m["source_id"], "title": m["title"], "notes": m["notes"],
                  "verification_state": state, "assets_are_real": catalog["assets_are_real"],
                  "source_duration": catalog["source_duration"]}
        found[m["source_id"]] = {"public": public, "catalog_path": path / m["catalog_file"]}
    return found, problems


class Service:
    """Очередь и запуски. Один фоновый поток: запуски идут строго по одному, бюджет у каждого свой."""

    def __init__(self, config):
        self.config = config
        self.mode = "demo" if config.demo else "scripted" if config.scripted else "live"
        self.sources, self.source_problems = load_sources(config.sources)
        if self.mode == "live":
            self.sources = {k: v for k, v in self.sources.items() if v["public"]["assets_are_real"]}
        self.runs = Path(config.runs)
        self.runs.mkdir(parents=True, exist_ok=True)
        self.queue, self.waiting, self.lock = queue.Queue(), [], threading.Lock()
        self.problem = self.check_ready()
        self.recover()
        self.worker = threading.Thread(target=self.work, name="cutcraft-runs", daemon=True)

    def check_ready(self):
        if not self.sources:
            return "Нет проверенных комплектов источников"
        if self.config.demo:
            return None
        try:
            settings("TEXT_MODEL_NAME")
            settings("VISION_MODEL_NAME")
        except ModelError as exc:
            return f"Живой режим не настроен: {exc}"
        return None

    def recover(self):
        """Очередь живёт в памяти: после перезапуска незавершённые запуски закрываются явной ошибкой."""
        for run_dir in self.runs.iterdir():
            data = read_json(run_dir / "run.json")
            if isinstance(data, dict) and data.get("state") in ("queued", "running"):
                data.update(state="finished", result_status="failed", finished_at=utc_now(), current_stage=None,
                            error={"code": "internal_error", "stage": data.get("current_stage"),
                                   "message": "Сервис перезапущен до завершения запуска."})
                orchestrator.save(run_dir / "run.json", data)

    def start(self):
        self.worker.start()

    # --- запуски ------------------------------------------------------------------------

    def live_runs_today(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        count = 0
        for run_dir in self.runs.iterdir():
            request = read_json(run_dir / "request.json")
            if isinstance(request, dict) and request.get("mode") == "live" and str(request.get("created_at", "")).startswith(today):
                count += 1
        return count

    def create(self, payload):
        if not isinstance(payload, dict) or not set(payload) <= {"source_id", "task"}:
            raise ApiError(400, "invalid_request", "Нужен объект с полями source_id и task")
        key = payload.get("source_id")
        if not isinstance(key, str) or not orchestrator.RUN_ID.fullmatch(key):
            raise ApiError(400, "invalid_request", "Неверный source_id")
        source = self.sources.get(key)
        if source is None:
            raise ApiError(404, "source_not_found", "Источник не найден")
        task = payload.get("task")
        if isinstance(task, str):
            task = task.strip()
        try:
            validate_task(task)
        except ContractError as exc:
            raise ApiError(400, "invalid_request", str(exc)) from None
        if self.problem:
            raise ApiError(503, "service_unavailable", self.problem)
        mode = self.mode
        with self.lock:
            if len(self.waiting) >= self.config.queue_limit:
                raise ApiError(429, "queue_full", "Очередь заполнена, попробуйте через 5 секунд", {"Retry-After": "5"})
            if mode == "live" and self.live_runs_today() >= self.config.daily_live_runs:
                raise ApiError(429, "daily_limit", "Дневной лимит живых запусков исчерпан, он обновится в 00:00 UTC")
            run_id = orchestrator.new_run_id()
            run_dir = self.runs / run_id
            run_dir.mkdir()
            created = utc_now()
            request = {"source_id": payload["source_id"], "task": task, "mode": mode, "created_at": created}
            orchestrator.save(run_dir / "request.json", request)
            orchestrator.save(run_dir / "run.json", {"schema_version": "1.0", "run_id": run_id, "state": "queued",
                                                      "mode": mode, "task": task, "source_id": payload["source_id"],
                                                      "created_at": created})
            orchestrator.metrics_snapshot(run_dir, run_id)
            self.waiting.append(run_id)
            self.queue.put((run_id, time.monotonic()))
        return {"run_id": run_id, "state": "queued", "status_url": f"{API}/runs/{run_id}"}

    def work(self):
        while True:
            run_id, queued_at = self.queue.get()
            with self.lock:
                self.waiting.remove(run_id)
            try:
                self.execute(run_id, round((time.monotonic() - queued_at) * 1000, 1))
            except Exception:
                traceback.print_exc()
            finally:
                self.queue.task_done()

    def execute(self, run_id, queue_ms):
        run_dir = self.runs / run_id
        request = read_json(run_dir / "request.json")
        try:
            source = self.sources[request["source_id"]]
            status = orchestrator.run(request["task"], source["catalog_path"], run_dir, request["mode"] == "demo",
                                      run_id=run_id, source_id=request["source_id"], prepared=True, queue_ms=queue_ms,
                                      limits=self.config.limits, scripted=request["mode"] == "scripted")
            print(f"{run_id}: {status}", file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"{run_id}: {orchestrator.safe_message(exc)}", file=sys.stderr, flush=True)
            data = read_json(run_dir / "run.json") or {}
            if data.get("state") != "finished":  # main.run упал раньше, чем завёл run.json
                data.update(state="finished", result_status="failed", finished_at=utc_now(),
                            error={"code": "internal_error", "stage": None, "message": "Запуск не начался."})
                orchestrator.save(run_dir / "run.json", data)

    def run_dir(self, run_id):
        if not orchestrator.RUN_ID.fullmatch(run_id or "") or not (self.runs / run_id / "run.json").is_file():
            raise ApiError(404, "run_not_found", "Запуск не найден")
        return self.runs / run_id

    def public(self, run_id):
        data = read_json(self.run_dir(run_id) / "run.json")
        if not isinstance(data, dict):
            raise ApiError(404, "run_not_found", "Запуск не найден")
        state = data.get("state")
        with self.lock:
            position = self.waiting.index(run_id) + 1 if run_id in self.waiting else None
        finished = state == "finished"
        error = data.get("error") if finished else None
        report = finished and (self.runs / run_id / "report.html").is_file()
        return {"run_id": run_id, "state": state, "queue_position": position if state == "queued" else None,
                "mode": data.get("mode"), "source_id": data.get("source_id"), "task": data.get("task"),
                "created_at": data.get("created_at"), "started_at": data.get("started_at"),
                "finished_at": data.get("finished_at"), "duration_seconds": data.get("duration_seconds"),
                "stage": data.get("current_stage") if state == "running" else None,
                "iteration": data.get("current_iteration") if state == "running" else None,
                "result_status": data.get("result_status") if finished else None,
                "error": {k: error.get(k) for k in ("code", "stage", "message")} if isinstance(error, dict) else None,
                "revisions": data.get("revisions") if finished else None,
                "report_url": f"{API}/runs/{run_id}/artifacts/report" if report else None,
                "usage": data.get("usage") if finished else None}

    def recent(self, limit=20):
        runs = []
        for run_dir in self.runs.iterdir():
            data = read_json(run_dir / "run.json")
            if isinstance(data, dict) and orchestrator.RUN_ID.fullmatch(run_dir.name):
                runs.append((data.get("created_at") or "", run_dir.name))
        return [self.public(run_id) for _, run_id in sorted(runs, reverse=True)[:limit]]

    def health(self):
        return {"status": "ok" if not self.problem else "degraded", "mode": self.mode,
                "ready": self.problem is None, "problem": self.problem, "auth_required": bool(self.config.access_code),
                "queue": len(self.waiting), "queue_limit": self.config.queue_limit, "workers": 1,
                "daily_live_runs": self.config.daily_live_runs, "live_runs_today": self.live_runs_today(),
                "limits": self.config.limits.as_dict()}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CutCraft"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_PATCH(self):
        self.dispatch("PATCH")

    @property
    def service(self):
        return self.server.service

    def log_request(self, code="-", size="-"):
        # Опрос состояния формой (GET каждые 2 с) в журнал не пишется: только изменения и ошибки.
        if self.server.quiet or (self.command == "GET" and isinstance(code, int) and code < 400):
            return
        super().log_request(code, size)

    # --- ответы -------------------------------------------------------------------------

    def send(self, status, body, content_type, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, obj, headers=None):
        obj = {"schema_version": "1.0", **obj}
        if "error" in obj and "run_id" not in obj:
            obj["error"]["retry_after_seconds"] = 5 if obj["error"]["code"] == "queue_full" else None
        self.send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", headers)

    def send_empty(self, status=204, headers=None):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()

    # --- доступ -------------------------------------------------------------------------

    def authorized(self):
        code = self.service.config.access_code
        if not code:
            return True
        header = self.headers.get("X-Access-Code", "")
        if header and hmac.compare_digest(header.encode("utf-8"), code.encode("utf-8")):
            return True
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(SESSION_COOKIE)
        except CookieError:
            cookie = None
        return cookie is not None and hmac.compare_digest(cookie.value.encode("utf-8"),
                                                          session_token(code).encode("utf-8"))

    def require_access(self):
        if not self.authorized():
            raise ApiError(401, "unauthorized", "Нужен код доступа")

    def body(self):
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise ApiError(415, "unsupported_media_type", "Нужен Content-Type: application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ApiError(400, "invalid_request", "Неверный Content-Length") from None
        if length < 0:
            raise ApiError(400, "invalid_request", "Неверный Content-Length")
        if length > MAX_BODY:
            raise ApiError(413, "payload_too_large", "Слишком большой запрос")
        data = self.rfile.read(length)
        self.body_read = True
        try:
            return json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "invalid_request", "Тело запроса — не JSON") from None

    # --- маршруты -----------------------------------------------------------------------

    def dispatch(self, method):
        self.body_read = False
        try:
            path = urlsplit(self.path).path
            handler, allowed, args = self.route(method, path)
            if handler is None:
                if allowed:
                    raise ApiError(405, "invalid_request", "Метод не поддерживается", {"Allow": ", ".join(allowed)})
                raise ApiError(404, "invalid_request", "Нет такого адреса")
            handler(*args)
        except ApiError as exc:
            if exc.status == 401:
                time.sleep(0.5)  # перебор кода доступа становится медленным
            if not self.body_read and self.headers.get("Content-Length", "0") not in ("", "0"):
                self.close_connection = True  # непрочитанное тело сломало бы следующий запрос соединения
            self.send_json(exc.status, {"error": {"code": exc.code, "message": exc.message}}, exc.headers)
        except Exception:
            traceback.print_exc()
            self.close_connection = True
            self.send_json(500, {"error": {"code": "internal_error", "message": "Внутренняя ошибка сервиса."}})

    def route(self, method, path):
        parts = [p for p in path.split("/") if p]
        table = {}
        if path == f"{API}/health":
            table = {"GET": (self.health, ())}
        elif path == f"{API}/session":
            table = {"POST": (self.login, ()), "DELETE": (self.logout, ())}
        elif path == f"{API}/sources":
            table = {"GET": (self.list_sources, ())}
        elif path == f"{API}/runs":
            table = {"GET": (self.list_runs, ()), "POST": (self.create_run, ())}
        elif len(parts) == 4 and path.startswith(f"{API}/runs/"):
            table = {"GET": (self.get_run, (parts[3],))}
        elif len(parts) == 6 and path.startswith(f"{API}/runs/") and parts[4] == "artifacts":
            table = {"GET": (self.get_artifact, (parts[3], parts[5]))}
        handler, args = table.get(method, (None, ()))
        return handler, sorted(table), args

    def health(self):
        self.send_json(200, self.service.health())

    def login(self):
        payload = self.body()
        code = self.service.config.access_code
        given = payload.get("access_code") if isinstance(payload, dict) else None
        if not code:
            return self.send_empty()
        if not isinstance(given, str) or not hmac.compare_digest(given.encode("utf-8"), code.encode("utf-8")):
            raise ApiError(401, "unauthorized", "Неверный код доступа")
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
        self.send_empty(204, {"Set-Cookie": f"{SESSION_COOKIE}={session_token(code)}; Path=/; HttpOnly; "
                                            f"SameSite=Lax; Max-Age=2592000{secure}"})

    def logout(self):
        self.send_empty(204, {"Set-Cookie": f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"})

    def list_sources(self):
        self.require_access()
        self.send_json(200, {"sources": [s["public"] for s in self.service.sources.values()]})

    def list_runs(self):
        self.require_access()
        self.send_json(200, {"runs": self.service.recent()})

    def create_run(self):
        self.require_access()
        run = self.service.create(self.body())
        self.send_json(202, run, {"Location": run["status_url"]})

    def get_run(self, run_id):
        self.require_access()
        run = self.service.public(run_id)
        keys = ("run_id", "state", "mode", "source_id", "task", "created_at", "started_at",
                "finished_at", "result_status", "error", "report_url")
        self.send_json(200, {key: run[key] for key in keys})

    def get_artifact(self, run_id, name):
        self.require_access()
        run = self.service.public(run_id)
        folder = self.service.run_dir(run_id)
        if name == "report" and run["report_url"]:
            self.send(200, (folder / "report.html").read_bytes(), "text/html; charset=utf-8",
                      {"Content-Security-Policy": REPORT_CSP})
        elif name == "short" and run["state"] == "finished" and (folder / "short.mp4").is_file():
            self.send(200, (folder / "short.mp4").read_bytes(), "video/mp4")
        else:
            raise ApiError(404, "artifact_not_found", "Файл недоступен")


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, service, *, quiet=False):
        super().__init__(address, Handler)
        self.service, self.quiet = service, quiet

    def server_bind(self):
        # HTTPServer.server_bind делает обратный DNS-запрос (getfqdn), на некоторых сетях это десятки секунд.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def config_from_env(demo=False):
    load_environment()
    env = os.environ
    return Config(demo=demo or env.get("CUTCRAFT_DEMO") == "1", access_code=env.get("CUTCRAFT_ACCESS_CODE", "").strip(),
                  sources=Path(env.get("CUTCRAFT_SOURCES") or ROOT / "data/sources"),
                  runs=Path(env.get("CUTCRAFT_RUNS") or ROOT / "output/service"),
                  queue_limit=int(env.get("CUTCRAFT_QUEUE_LIMIT", "2")),
                  daily_live_runs=int(env.get("CUTCRAFT_DAILY_LIVE_RUNS", "20")))


def main(argv=None):
    parser = argparse.ArgumentParser(description="CutCraft: API /api/v1")
    parser.add_argument("--demo", action="store_true", help="Фиксированные ответы ролей, без LLM")
    parser.add_argument("--host", default=os.environ.get("CUTCRAFT_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CUTCRAFT_PORT", "8000")))
    args = parser.parse_args(argv)
    config = config_from_env(args.demo)
    if args.host not in LOCAL_HOSTS and not config.access_code:
        parser.error("Сервис будет доступен из сети: задайте CUTCRAFT_ACCESS_CODE")
    service = Service(config)
    for problem in service.source_problems:
        print(f"Источник пропущен: {problem}", file=sys.stderr)
    if service.problem:
        print(f"Сервис не готов к запускам: {service.problem}", file=sys.stderr)
    service.start()
    server = Server((args.host, args.port), service)
    mode = "демо" if config.demo else "live"
    print(f"CutCraft ({mode}): http://{args.host}:{args.port}/  источников: {len(service.sources)}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
