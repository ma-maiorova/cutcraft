"""One isolated job for the web studio. The command line workflow stays independent."""
import html
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys

from contracts import ContractError, MIN_SHORT_SECONDS, validate_task
from planner import NoSuitableStory
from main import new_run_id, resolve_frames, run
from runtime_protocols import RunBudgetExceeded
from render import render_report
from model_client import InvalidModelOutput, ModelError
from scripts.ingest import ingest, IngestError
from scripts.render_short import render
from scripts.source_bundle import digest, read, verify

ROOT = Path(__file__).resolve().parent
SOURCES = {"open-culture-voices": "Open Culture Voices", "shtern_big_bang": "Интервью Бориса Штерна",
           "ryazan-post": "Интервью с Ольгой Дворецковой"}
ORIGINALS = {"open-culture-voices": "open-culture-voices.webm", "shtern_big_bang": "shtern_big_bang.mp4",
             "ryazan-post": "ryazan-post.mp4"}
AUTO = ("Выбери одну законченную мысль. Для интервью сохрани самостоятельный ответ или вопрос и ответ "
        "одного собеседника. Оставь начало ответа. Не объединяй разные ответы ради хронометража. "
        "Для монолога выбери тезис, пример и вывод по одной теме. Заголовки напиши на языке исходника.")
MAX_SIZE = 100 * 1024 * 1024
FORMATS = {".mp4": "mov", ".mov": "mov", ".webm": "matroska"}


class InputError(ValueError):
    pass


def normalize_upload(video, dest):
    """Force the expected demuxer. Only the normalized file reaches ingest and render."""
    if video.suffix.lower() not in FORMATS or not 0 < video.stat().st_size <= MAX_SIZE:
        raise InputError("Выберите MP4, MOV или WebM до 100 МиБ.")
    source = ["-protocol_whitelist", "file", "-f", FORMATS[video.suffix.lower()], "-i", str(video)]
    try:
        info = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", *source, "-show_entries",
             "format=duration:stream=codec_type,width,height", "-of", "json"],
            stderr=subprocess.DEVNULL, timeout=15))
        try:
            duration = float(info.get("format", {}).get("duration"))
        except (TypeError, ValueError):
            duration = math.nan
        if not math.isfinite(duration):
            raise InputError("Не удалось определить длительность видео. Попробуйте другой файл.")
        if not MIN_SHORT_SECONDS <= duration <= 300:
            raise InputError(f"Длина исходника должна быть от {MIN_SHORT_SECONDS} секунд до 5 минут.")
        streams = info.get("streams", [])
        if not any(s["codec_type"] == "audio" for s in streams):
            raise InputError("Нет аудиодорожки. Выберите видео с речью.")
        size = max((s.get("width", 0) * s.get("height", 0) for s in streams), default=0)
        if not 0 < size <= 4096 * 2160:
            raise InputError("Нужна видеодорожка с разрешением до 4K.")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *source, "-t", "300",
                        "-map", "0:V:0", "-map", "0:a:0", "-map_metadata", "-1",
                        "-vf", "scale=w='min(iw,1280)':h='min(ih,1280)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
                        "-r", "30", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
                        "-c:a", "aac", "-ac", "2", str(dest)], check=True, timeout=180, stderr=subprocess.DEVNULL)
    except (subprocess.SubprocessError, json.JSONDecodeError):
        raise InputError("Не удалось прочитать видео. Проверьте формат и звук.") from None


def public_report(work, catalog, credit, failure=None):
    """Render a separate report from validated plans, without paths or raw errors."""
    run_dir, public = work / "run", work / "public"
    public.mkdir()
    data = read(run_dir / "input.json")
    frames = resolve_frames(data["catalog"], catalog.parent)
    events = read(run_dir / "events.json")
    status = read(run_dir / "status.json")
    for event in events["events"]:
        if event["stage"] == "input":
            event["outputs"] = []
        if event["state"] == "error":
            event["message"] = failure or "Ошибка обработки"
    if failure:
        status.update(message=failure, error_type="Ошибка")
    for name, value in (("input", data), ("events", events), ("status", status)):
        (public / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
    for filename in ("plan_0.json", "review_0.json", "plan_1.json", "review_1.json"):
        if (run_dir / filename).is_file():
            shutil.copyfile(run_dir / filename, public / filename)
    render_report(public, frames, metrics_dir=run_dir)
    report = public / "report.html"
    note = "<aside>" + html.escape(credit) + "</aside>"
    report.write_text(report.read_text(encoding="utf-8").replace("</body>", note + "</body>"), encoding="utf-8")


def model_failure(exc, work):
    events = work / "run/events.json"
    last = (read(events)["events"] or [{}])[-1] if events.is_file() else {}
    role = {"reviewer": "Проверяющий", "planner": "Монтажёр"}.get(last.get("actor"), "Модель")
    print("Model failure:", last.get("stage"), exc.code, flush=True)
    if "401" in str(exc):
        return "OpenRouter отклонил API-ключ. Проверьте ключ и повторите попытку."
    if "429" in str(exc):
        return f"{role}. Лимит запросов OpenRouter. Попробуйте позже."
    if exc.code == "model_timeout":
        return f"{role} не успел ответить за отведённое время. Попробуйте позже."
    if exc.code == "invalid_model_output":
        if exc.partial is not None:
            return f"{role} исчерпал лимит токенов до завершения ответа."
        if isinstance(exc, InvalidModelOutput) and "15–45 секунд" in str(exc):
            return "Монтажёр не подобрал связный отрывок на 15–45 секунд. Попробуйте уточнить тему."
        if isinstance(exc, InvalidModelOutput):
            return str(exc)[:400]
        return f"{role} вернул нечитаемый JSON. Повторите запуск."
    return f"{role} недоступен. Проверьте подключение к OpenRouter и настройки модели."


def matching_source(upload):
    """Reuse only verified input assets, never a previous plan or review."""
    if not upload.is_file() or upload.suffix.lower() not in FORMATS:
        return None
    size = upload.stat().st_size
    for name, filename in ORIGINALS.items():
        original = ROOT / "media" / filename
        if not original.is_file() or original.stat().st_size != size:
            continue
        if not (ROOT / "data/prepared" / name / "transcript.json").is_file():
            continue
        if digest(upload) == digest(original):
            return name
    return None


def execute(work, source, task, demo, upload=None):
    task = validate_task(task.strip() or AUTO)
    transcript = None
    if source == "upload" and not upload:
        raise InputError("Сначала загрузите видео.")
    library = matching_source(upload) if source == "upload" else source
    if library is None:
        video = work / "video.mp4"
        normalize_upload(upload, video)
        (work / "speech").touch()
        catalog = ingest(video, work / "prepared", model=os.getenv("CUTCRAFT_WHISPER", "base"),
                         min_duration=MIN_SHORT_SECONDS, studio_mode=True)
        credit = "Пользовательская загрузка. Текст распознан автоматически, ручная сверка не проводилась."
    elif library in SOURCES and (ROOT / "data/sources" / library / "source-manifest.json").is_file():
        folder = ROOT / "data/sources" / library
        m, _, state = verify(folder)
        catalog = folder / "catalog.json"
        video = ROOT / "media" / ORIGINALS[library]
        transcript = ROOT / "data/prepared" / library / "transcript.json"
        if not transcript.exists():
            transcript = None
        credit = " · ".join(filter(None, [m["title"], m["source_url"], m["usage_note"], m["notes"], state]))
    else:
        raise InputError("Выберите источник из списка.")
    try:
        status = run(task, catalog, work / "run", demo=demo, run_id=new_run_id(), source_id=source,
                     continuous=True)
    except (ContractError, ModelError, RunBudgetExceeded) as exc:
        if isinstance(exc, RunBudgetExceeded):
            failure = "Исчерпан лимит времени или запросов. Попробуйте ещё раз позже."
        elif isinstance(exc, NoSuitableStory):
            failure = str(exc)
        elif isinstance(exc, ModelError):
            failure = model_failure(exc, work)
        else:
            failure = "Не удалось получить корректный результат. Попробуйте другую тему или источник."
        print("Studio failure:", failure[:400], flush=True)
        if (work / "run/plan_0.json").is_file():
            public_report(work, catalog, credit, failure)
            return {"error": failure, "partial": True}
        return {"error": failure}
    public_report(work, catalog, credit)
    result = {"status": status, "video": None}
    if video.is_file() and (source == "upload" or transcript):
        (work / "rendering").touch()
        try:
            path = render(work / "run", video, transcript, log=lambda _: None, allow_demo=demo, compact=source == "upload")
            result["video"] = path.name
        except Exception as exc:
            print("Preview failed:", type(exc).__name__, flush=True)
    return result


def worker(work):
    try:
        request = read(work / "request.json")
        result = execute(work, request["source"], request["task"], request["demo"],
                         Path(request["upload"]) if request["upload"] else None)
    except InputError as exc:
        result = {"error": str(exc)}
    except IngestError:
        result = {"error": "Не удалось выделить достаточно речи для шортса. Попробуйте видео с более длинной непрерывной речью."}
    except ModelError as exc:
        result = {"error": model_failure(exc, work)}
    except ContractError:
        result = {"error": "Не удалось составить корректный монтажный план. Попробуйте другую тему или источник."}
    except Exception as exc:
        print("Job failed:", type(exc).__name__, flush=True)
        result = {"error": "Не удалось завершить обработку. Проверьте источник или попробуйте позже."}
    (work / "result.json").write_text(json.dumps(result), encoding="utf-8")


if __name__ == "__main__":
    worker(Path(sys.argv[1]))
