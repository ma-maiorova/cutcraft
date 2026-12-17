"""Оркестратор CutCraft: один RunContext на запуск, одна доработка, итоговый статус и отчёт.

Цикл: вход → монтажёр → проверка кодом → критик → доработка при замечаниях → проверка кодом → повторный критик.
В папку запуска по мере работы пишутся:
  результаты ролей — plan_0.json, review_0.json, plan_1.json, review_1.json;
  служебные файлы — run.json (состояние и итог), input.json, events.json, history.json, status.json;
  метрики — metrics/calls.jsonl, metrics/http_requests.jsonl, metrics/stages.jsonl;
  report.html — отчёт по сохранённым файлам.
Форматы — docs/CONTRACTS.md, раздел «Папка запуска».
"""
import argparse
import copy
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from contracts import ContractError, validate_catalog, validate_plan, validate_review, validate_revision, validate_task
from model_client import ModelError, load_environment
from planner import build_plan, revise_plan, continuous_catalog, choose_timed_plan
from reviewer import review_plan
from render import render_report
from run_context import STAGES, JsonlMetrics, Limits, MetricsWriteError, RunContext, error_code, read_metrics, utc_now
from runtime_protocols import RunBudgetExceeded
from scripts.source_bundle import MANIFEST, verify

ROOT = Path(__file__).resolve().parent
RUN_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
PROMPTS = {"planner_prompt_sha256": ROOT / "prompts/planner.txt", "reviewer_prompt_sha256": ROOT / "prompts/reviewer.txt"}
UNCHANGED = "Доработка не изменила план"
REASON_ONLY = "Доработка изменила только пояснение монтажёра selection_reason"
# Поля сцены, которые проверяющий не получает (reviewer.review_payload): аргументы монтажёра.
# Кадры, транскрипт и неиспользованные фрагменты, которые он видит, выводятся из остальных полей сцены.
HIDDEN_FROM_REVIEWER = ("selection_reason",)
PUBLIC_ERRORS = {
    "budget_exceeded": "Исчерпан бюджет запуска: общий срок или лимит запросов к моделям.",
    "model_unavailable": "Модель или провайдер недоступны.",
    "model_timeout": "Модель не ответила вовремя.",
    "invalid_model_output": "Ответ модели не прошёл проверку формата.",
    "invalid_input": "Входные данные не прошли проверку.",
    "internal_error": "Внутренняя ошибка сервиса.",
}


def save(path, obj):
    """JSON пишется во временный файл и подменяет старый: сервис и отчёт не прочитают половину файла."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return obj


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def resolve_frames(catalog, base):
    result = {}
    for segment in catalog["segments"]:
        for name in segment["frame_paths"]:
            path = (base / name).resolve()
            if not path.is_relative_to(base.resolve()):
                raise ValueError("Картинки должны находиться внутри каталога данных")
            if not path.is_file():
                raise FileNotFoundError(f"Не найден кадр: {path}")
            result[name] = path
    return result


def relative(path):
    try:
        return str(Path(path).resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def scrub(text):
    """Без локальных путей: корень проекта и домашняя папка не попадают в отчёт и API."""
    text = str(text).replace(str(ROOT) + os.sep, "")
    home = str(Path.home())
    if len(home) > 1:
        text = text.replace(home, "~")
    return text[:500]


def explain(exc, stage=None):
    """Код ошибки и пояснение для status.json, run.json, отчёта и API. Текст своих исключений (клиент, контракты,
    бюджет) показывается как есть: в нём нет ключа и заголовков. У прочих — общая фраза и тип."""
    code = error_code(exc, stage)
    if isinstance(exc, (ModelError, ContractError, RunBudgetExceeded, MetricsWriteError)) or code == "invalid_input":
        text = scrub(exc) or PUBLIC_ERRORS[code]
    else:
        text = f"{PUBLIC_ERRORS[code]} ({type(exc).__name__})"
    return code, text[:500]


def safe_message(exc, stage=None):
    return f"{type(exc).__name__}: {explain(exc, stage)[1]}"[:500]


def for_reviewer(plan):
    """Сцены в том виде, в каком их получает проверяющий. Только для сравнения: форму плана проверяют контракты."""
    scenes = plan.get("scenes") if isinstance(plan, dict) else None
    if not isinstance(scenes, list):
        return plan
    return [{k: v for k, v in s.items() if k not in HIDDEN_FROM_REVIEWER} if isinstance(s, dict) else s
            for s in scenes]


def same_for_reviewer(before, after):
    """Причина не проверять доработку повторно или None, если проверяющий увидит изменения.
    Изменение одного selection_reason доработкой не считается: критик получил бы те же сцены."""
    if for_reviewer(after) != for_reviewer(before):
        return None
    if after == before:
        return UNCHANGED
    changed = [new["scene_id"] for old, new in zip(before["scenes"], after["scenes"]) if old != new]
    return f"{REASON_ONLY} ({', '.join(changed)}), а его проверяющий не видит"


def revise_note(before, after):
    if after == before:
        return "Монтажёр вернул план без изменений"
    if for_reviewer(after) == for_reviewer(before):
        return "Монтажёр изменил только пояснение selection_reason, сцены для проверяющего те же"
    return ""


def new_run_id():
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)


def code_state():
    """Commit и наличие локальных правок. На стенде без .git — CUTCRAFT_CODE_REVISION из сборки."""
    revision = os.environ.get("CUTCRAFT_CODE_REVISION") or None
    if (ROOT / ".git").exists():
        try:
            git = lambda *args: subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                                               timeout=10, check=True).stdout.strip()
            head = git("rev-parse", "HEAD")
            if head:
                return head, git("status", "--porcelain") != ""
        except (OSError, subprocess.SubprocessError):
            pass
    return revision, None


def models(demo):
    # Только имена моделей из .env/окружения, без ключа.
    if demo:
        return None
    load_environment()
    return {"planner": os.environ.get("TEXT_MODEL_NAME", ""), "reviewer": os.environ.get("VISION_MODEL_NAME", "")}


def metrics_snapshot(out, run_id, *, status=None, queue_ms=None, execution_ms=None, finalization_ms=None):
    """Project the append-only journals into a portable metrics document."""
    def rows(kind, fields):
        return [{key: item.get(key) for key in fields.split()} for item in read_metrics(out / "metrics", kind)]

    calls = rows("chat", "call_id stage iteration attempt requested_model actual_model started_at duration_ms "
                 "outcome error_code prompt_tokens completion_tokens total_tokens reasoning_tokens usage_available")
    requests = rows("model_metadata", "request_id kind started_at duration_ms outcome http_status error_code")
    stages = rows("stage", "span_id stage iteration started_at offset_ms duration_ms outcome error_code")
    known = [c["total_tokens"] for c in calls if c["total_tokens"] is not None]
    totals = {"queue_ms": queue_ms, "execution_ms": execution_ms, "finalization_ms": finalization_ms,
              "chat_attempts": len(calls), "retries": sum(c["attempt"] > 1 for c in calls),
              "revisions": sum(s["stage"] == "revise" for s in stages), "known_total_tokens": sum(known),
              "usage_complete": len(known) == len(calls), "result_status": status}
    save(out / "metrics.json", {"schema_version": "1.0", "run_id": run_id, "calls": calls,
                                "http_requests": requests, "stages": stages, "totals": totals})


class RunRecord:
    """run.json: состояние запуска для сервиса и итог для эксперимента.
    run_id, mode, result_status, task и catalog_sha256 читает scripts/rating_kit.py."""

    def __init__(self, out, **fields):
        self.path = out / "run.json"
        self.cutoff = None
        self.queue_ms = fields.pop("queue_ms")
        try:
            queued = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
        except ValueError:
            queued = {}
        revision, dirty = code_state()
        self.data = {"schema_version": "1.0", "run_id": None, "state": "running", "mode": None, "task": None,
                     "source_id": None, "catalog_path": None, "catalog_sha256": None, "models": None, "limits": None,
                     **{key: digest(path) for key, path in PROMPTS.items()},
                     "code_revision": revision, "code_dirty": dirty,
                     "created_at": queued.get("created_at") or utc_now(), "started_at": utc_now(), "finished_at": None,
                     "duration_seconds": None, "current_stage": None, "current_iteration": None,
                     "result_status": None, "error": None, "revisions": 0, "artifacts": None, "usage": None}
        self.data.update(fields)
        self.write()

    def update(self, **fields):
        self.data.update(fields)
        self.write()

    def write(self):
        save(self.path, self.data)

    def finish(self, status, *, out, started, context, history, revisions, report, error=None):
        def present(name):
            return name if (out / name).is_file() else None
        final = f"plan_{len(history) - 1}.json" if history and status != "failed" else None
        cutoff = self.cutoff if self.cutoff is not None else time.monotonic()
        metrics_snapshot(out, self.data["run_id"], status=status, queue_ms=self.queue_ms,
                         execution_ms=round((cutoff - started) * 1000, 1),
                         finalization_ms=round((time.monotonic() - cutoff) * 1000, 1))
        self.update(state="finished", finished_at=utc_now(), duration_seconds=round(time.monotonic() - started, 2),
                    current_stage=None, current_iteration=None, result_status=status, error=error,
                    revisions=revisions, usage=context.summary(),
                    artifacts={"initial_plan": present("plan_0.json"), "initial_review": present("review_0.json"),
                               "revised_plan": present("plan_1.json"), "revision_review": present("review_1.json"),
                               "final_plan": final, "report": "report.html" if report else None})


class Journal:
    """events.json: порядок шагов, исполнитель, состояние, артефакты. Переписывается после каждого события,
    чтобы сбой не стирал уже полученное. Формат описан в docs/RUN_HISTORY_UI.md.
    Этапы runtime_protocols идут внутри stage_scope: их интервалы попадают в metrics/stages.jsonl."""

    def __init__(self, out, context=None, record=None):
        self.path, self.events, self.failed = out / "events.json", [], None
        self.context, self.record = context, record

    def log(self, stage, actor, state, *, iteration=None, inputs=(), outputs=(), message=""):
        self.events.append({"seq": len(self.events) + 1, "stage": stage, "actor": actor, "iteration": iteration,
                            "state": state, "inputs": list(inputs), "outputs": list(outputs), "message": message})
        save(self.path, {"schema_version": "1.0", "events": self.events})

    def step(self, stage, actor, fn, *, iteration=None, inputs=(), outputs=(), message=""):
        """outputs и message могут быть функциями от результата шага."""
        if self.record is not None:
            self.record.update(current_stage=stage, current_iteration=iteration)
        try:
            if self.context is not None and stage in STAGES:
                with self.context.stage_scope(stage, iteration):
                    result = fn()
                    if self.context.remaining_seconds() <= 0:
                        raise RunBudgetExceeded("Исчерпан общий срок выполнения")
            else:
                result = fn()
        except Exception as exc:
            self.failed = (stage, iteration)
            self.log(stage, actor, "error", iteration=iteration, inputs=inputs,
                     outputs=[] if callable(outputs) else outputs, message=safe_message(exc, stage))
            raise
        self.log(stage, actor, "done", iteration=iteration, inputs=inputs,
                 outputs=outputs(result) if callable(outputs) else outputs,
                 message=message(result) if callable(message) else message)
        return result

    def skip(self, iteration, reason):
        for stage, actor in (("revise", "planner"), ("revision_check", "code"), ("review", "reviewer")):
            self.log(stage, actor, "skipped", iteration=iteration, message=reason)


def run(task, catalog_path, out, demo=False, *, controlled_defect=False, limits=None, run_id=None,
        source_id=None, prepared=False, scripted=False, queue_ms=0, continuous=False, demo_scene=None):
    """Один запуск цикла. Возвращает итоговый статус. При ошибке сохраняет историю, failed с кодом и пояснением,
    частичный отчёт и пробрасывает исключение. prepared=True — папку с run.json в очереди создал сервис.
    scripted=True — HTTP-транспорт клиента подменён сценарием (scripts/form_check.py): mode в run.json — scripted,
    такой запуск не выдаётся за живой и не входит в оценку."""
    if demo_scene and not demo:
        raise ValueError("Готовая сцена доступна только в демо")
    if controlled_defect and (demo or scripted):
        raise ValueError("Контрольный дефект доступен только для реальных API-вызовов")
    if demo and scripted:
        raise ValueError("Демо и сценарные ответы не совмещаются")
    catalog_path, out = Path(catalog_path), Path(out)
    run_id = run_id or (out.name if RUN_ID.fullmatch(out.name) else new_run_id())
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("run_id: латиница, цифры, _ и -, не длиннее 64 символов")
    if prepared:
        if not out.is_dir() or any((out / name).exists() for name in ("input.json", "events.json", "status.json")):
            raise ValueError("Папка запуска должна быть подготовлена сервисом и ещё не использована")
    else:
        out.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    mode = "demo" if demo else "scripted" if scripted else "live"
    limits = limits or Limits()
    context = RunContext(run_id, JsonlMetrics(out / "metrics"), limits)
    metrics_snapshot(out, run_id, queue_ms=queue_ms)
    record = RunRecord(out, run_id=run_id, queue_ms=queue_ms, mode=mode, task=task, source_id=source_id,
                       catalog_path=relative(catalog_path), models=models(demo), limits=limits.as_dict())
    history, journal, frames, revisions = [], Journal(out, context, record), None, 0
    try:
        def load_input():
            validate_task(task)
            manifest = catalog_path.parent / MANIFEST
            if manifest.exists() or manifest.is_symlink():
                m, catalog, _ = verify(catalog_path.parent)
                if (manifest.parent / m["catalog_file"]).resolve() != catalog_path.resolve():
                    raise ValueError("В manifest указан другой каталог")
                record.update(source_id=source_id or m["source_id"])
            else:
                catalog = validate_catalog(json.loads(catalog_path.read_text(encoding="utf-8")))
            if continuous or catalog.get("schema_version") == "1.1":
                catalog = continuous_catalog(catalog)
            record.update(catalog_sha256=digest(catalog_path))
            save(out / "input.json", {"task": task, "catalog": catalog, "mode": mode, "catalog_path": relative(catalog_path),
                                      "models": models(demo), "controlled_defect": controlled_defect})
            return catalog, resolve_frames(catalog, catalog_path.parent)
        catalog, frames = journal.step("input", "code", load_input, outputs=["input.json"])
        def plan_initial():
            if demo_scene:
                segment_id, caption = demo_scene
                segment = next(s for s in catalog["segments"] if s["segment_id"] == segment_id)
                return {"schema_version": "1.1", "scenes": [{
                    "scene_id": "scene_1", "segment_id": segment_id, "caption": caption,
                    "source_start": segment["start"], "source_end": segment["end"],
                    "source_quote": segment["transcript"], "selection_reason": "Непрерывная мысль без склеек."
                }]}
            if continuous and not demo:
                return choose_timed_plan(task, catalog, runtime=context)
            return build_plan(task, catalog, demo=demo, runtime=context)

        draft = journal.step("plan", "planner", plan_initial,
                             iteration=0, inputs=["input.json"])
        plan = journal.step("plan_check", "code", lambda: save(out / "plan_0.json", validate_plan(draft, catalog)),
                            iteration=0, outputs=["plan_0.json"])
        if controlled_defect:
            save(out / "plan_generated.json", copy.deepcopy(plan))
            def inject():
                damaged = copy.deepcopy(plan)
                scene = damaged["scenes"][0]
                original = scene["caption"]
                scene["caption"] = "Большой взрыв произошёл вчера в Москве"
                save(out / "controlled_defect.json", {
                    "scene_id": scene["scene_id"], "field": "caption", "before": original,
                    "after": scene["caption"], "origin": "injected_by_code_for_demo"})
                return save(out / "plan_0.json", validate_plan(damaged, catalog))
            plan = journal.step("controlled_defect", "code", inject, iteration=0,
                                inputs=["plan_generated.json"], outputs=["controlled_defect.json", "plan_0.json"])
        status = "needs_human_review"
        previous = None  # Прошлый раунд: принятые и не изменённые сцены критик не перепроверяет.
        for iteration in range(limits.max_revisions + 1):  # первая проверка + одна доработка
            review = journal.step("review", "reviewer", lambda: save(out / f"review_{iteration}.json", validate_review(
                review_plan(task, catalog, plan, frames, demo=demo, previous=previous, runtime=context), plan)),
                iteration=iteration, inputs=[f"plan_{iteration}.json"], outputs=[f"review_{iteration}.json"])
            previous = {"plan": plan, "review": review}
            history.append(previous)
            save(out / "history.json", history)
            decisions = {i["decision"] for i in review["items"]}
            if decisions == {"accept"}:
                status = "demo_accepted" if demo else "accepted"
                if iteration == 0:
                    journal.skip(1, "Все сцены приняты с первой проверки")
                break
            if "needs_human_review" in decisions:
                if iteration == 0:
                    journal.skip(1, "Проверяющий передал план человеку")
                break
            if iteration == limits.max_revisions:
                break
            before = plan
            revisions += 1
            try:
                draft = journal.step("revise", "planner",
                                     lambda: revise_plan(task, catalog, before, review, demo=demo, runtime=context),
                                     iteration=1, inputs=["plan_0.json", "review_0.json"],
                                     message=lambda result: revise_note(before, result))
                def check_revision():
                    # Сначала полная проверка: принятые сцены, порядок и разрешённые поля. Затем сравнение того,
                    # что увидит проверяющий: правка без видимых ему изменений не содержательная, повторная проверка
                    # дала бы мнимое исправление или те же замечания за лишний запрос.
                    after = validate_revision(before, validate_plan(draft, catalog), review, catalog)
                    reason = same_for_reviewer(before, after)
                    return (None, reason) if reason else (save(out / "plan_1.json", after), "")
                revised, reason = journal.step("revision_check", "code", check_revision, iteration=1,
                                               outputs=lambda result: [] if result[0] is None else ["plan_1.json"],
                                               message=lambda result: result[1])
            except (ContractError, ModelError) as exc:
                if not continuous or (isinstance(exc, ModelError) and exc.code != "invalid_model_output"):
                    raise
                reason = "Доработка не прошла проверку. Сохранён исходный план с замечаниями."
                if journal.failed == ("revise", 1):
                    journal.log("revision_check", "code", "skipped", iteration=1, message=reason)
                journal.log("review", "reviewer", "skipped", iteration=1, message=reason)
                break
            if revised is None:
                journal.log("review", "reviewer", "skipped", iteration=1,
                            message=reason + ": повторная проверка не нужна, замечания остаются")
                break
            plan = revised
        record.cutoff = time.monotonic()
        if context.remaining_seconds() <= 0:
            raise RunBudgetExceeded("Исчерпан общий срок выполнения")
        record.update(current_stage="finish", current_iteration=None)
        with context.stage_scope("finish", None):
            save(out / "history.json", history)
            save(out / "status.json", {"status": status, "mode": mode, "seconds": round(time.monotonic() - started, 2),
                                       "revisions": revisions})
            journal.log("finish", "code", "done", outputs=["history.json", "status.json", "report.html"], message=status)
            render_report(out, frames)
        record.finish(status, out=out, started=started, context=context, history=history, revisions=revisions,
                      report=True)
        return status
    except Exception as exc:
        if record.cutoff is None:
            record.cutoff = time.monotonic()
        stage = record.data.get("current_stage")
        code, message = explain(exc, stage)
        try:
            save(out / "history.json", history)
            save(out / "status.json", {"status": "failed", "mode": mode, "error_type": type(exc).__name__,
                                       "error_code": code, "message": message,
                                       "seconds": round(time.monotonic() - started, 2)})
            if not journal.failed:
                journal.log("finish", "code", "error", message=safe_message(exc, stage))
        except Exception as save_exc:
            print(f"Состояние ошибки сохранено не полностью: {safe_message(save_exc)}", file=sys.stderr)
        report = False
        try:
            render_report(out, frames)  # Частичный отчёт: показать то, что успели сохранить.
            report = True
        except Exception as render_exc:
            print(f"Частичный отчёт не построен: {safe_message(render_exc)}", file=sys.stderr)
        try:
            record.finish("failed", out=out, started=started, context=context, history=history, revisions=revisions,
                          report=report, error={"code": code, "stage": stage, "message": message})
        except Exception as record_exc:
            print(f"run.json не обновлён: {safe_message(record_exc)}", file=sys.stderr)
        raise


def main():
    p = argparse.ArgumentParser(description="CutCraft: каркас подготовки эдита")
    p.add_argument("--task", default="Объясни результат и ограничения метода")
    p.add_argument("--catalog", type=Path, default=ROOT / "data/catalog.json")
    p.add_argument("--out", type=Path, default=ROOT / "output" / datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    p.add_argument("--demo", action="store_true", help="Фиксированные ответы, без LLM; не выдавать за реальных агентов")
    a = p.parse_args()
    try:
        status = run(a.task, a.catalog.resolve(), a.out.resolve(), a.demo)
    except Exception as exc:
        print(f"Запуск не завершён: {safe_message(exc)}. Статус: {a.out / 'status.json'}", file=sys.stderr)
        return 1
    print(f"{status}: {a.out.resolve() / 'report.html'}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
