"""Запуск CutCraft для показа. Результат — одна папка output/<timestamp>: план (report.html) и видео (short.mp4)."""
import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from contracts import validate_catalog, validate_task
from main import resolve_frames, run, safe_message
from model_client import settings
from run_context import Limits
sys.path.insert(0, str(ROOT / "scripts"))
from render import control_caption_remains
from render_short import RenderError, final_plan, render as render_short

TASK = "Объясни за 30 секунд, почему учёные уверены, что был Большой взрыв"


def default_video():
    """Исходное видео: CUTCRAFT_VIDEO, если задан, иначе единственный (первый по имени) .mp4 в папке media/."""
    if os.environ.get("CUTCRAFT_VIDEO"):
        return Path(os.environ["CUTCRAFT_VIDEO"])
    videos = sorted((ROOT / "media").glob("*.mp4"))
    return videos[0] if videos else ROOT / "media"


DEFAULT_CATALOG = ROOT / "data/catalog.json"
DEFAULT_VIDEO = default_video()


def make_short(run_dir, video, out=None):
    """Собрать shorts по итоговому плану. Сбой сборки видео не влияет на результат агентного цикла."""
    try:
        if video is None:
            catalog = json.loads((run_dir / "input.json").read_text(encoding="utf-8"))["catalog"]
            if "video_path" not in catalog:
                print("У каталога нет видео. Отчёт готов, для MP4 передайте исходник и транскрипт в render_short.py.")
                return None
        if video is not None and not video.is_file():
            print(f"Видео не подключено ({video}): shorts не собираем, отчёт готов.", flush=True)
            return None
        print("Собираем shorts по итоговому плану (модели не вызываются)...", flush=True)
        path = render_short(run_dir, video, out=out, log=lambda m: print("  " + m, flush=True))
    except (RenderError, OSError, ValueError, KeyError) as exc:
        print(f"Shorts не собран: {exc}", file=sys.stderr, flush=True)
        return None
    print("Видео: " + path.resolve().as_uri(), flush=True)
    return path


def preflight(catalog_path, live=False):
    catalog = validate_catalog(json.loads(catalog_path.read_text(encoding="utf-8")))
    frames = resolve_frames(catalog, catalog_path.parent)
    if live:
        settings("TEXT_MODEL_NAME")
        settings("VISION_MODEL_NAME")
    return len(catalog["segments"]), len(frames)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--live", action="store_true", help="Реальный запуск: 2–4 запроса к моделям, при сбоях до 2 повторов")
    modes.add_argument("--demo", action="store_true", help="Фиксированные ответы, без API")
    parser.add_argument("--controlled-defect", action="store_true", help="С --live: испортить одну подпись кодом, явно пометив тест")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--task", default=TASK)
    parser.add_argument("--video", type=Path, help="Переопределить исходное видео для сборки shorts")
    parser.add_argument("--no-short", action="store_true", help="Не собирать shorts")
    args = parser.parse_args(argv)
    if args.controlled_defect and not args.live:
        parser.error("--controlled-defect требует --live")
    catalog_path = args.catalog.resolve()
    video = args.video
    if video is None and catalog_path == DEFAULT_CATALOG:
        video = DEFAULT_VIDEO
    if not args.live and not args.demo:
        print("Укажите режим: --live (реальные модели, 2–4 запроса и до 2 повторов) или --demo (фиксированные ответы, без API).")
        return 0
    # Результат запуска — одна папка: план (report.html) и, после живого запуска, видео (short.mp4).
    current = ROOT / "output" / datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        validate_task(args.task)
        count, frames = preflight(catalog_path, live=args.live)
        print(f"Вход проверен: {count} фрагментов, {frames} кадров.", flush=True)
        limits = Limits()
        print(f"LIVE: 2–4 запроса к моделям, при сбоях до {limits.max_retries_per_run} повторов; не больше "
              f"{limits.max_model_attempts} попыток и {limits.execution_timeout_seconds} с на запуск." if args.live else
              "ДЕМО: фиксированные ответы, не проверка моделей.", flush=True)
        if args.controlled_defect:
            print("КОНТРОЛЬНЫЙ ДЕФЕКТ: код испортит первую подпись после ответа модели; реальные API-вызовы.", flush=True)
            status = run(args.task, catalog_path, current, controlled_defect=True)
        else:
            status = run(args.task, catalog_path, current, demo=args.demo)
    except Exception as exc:
        # Только безопасное объяснение из main.explain: без ключа, заголовков и локальных путей.
        print(f"Запуск не завершён: {safe_message(exc)}", file=sys.stderr)
        report = current / "report.html"
        if report.is_file():
            print("Частичный отчёт: " + report.resolve().as_uri())
        return 1
    print(f"Запуск: {status}")
    print("План: " + (current / "report.html").resolve().as_uri())
    if args.controlled_defect:
        defect = json.loads((current / "controlled_defect.json").read_text())
        review = json.loads((current / "review_0.json").read_text())
        detected = any(i["scene_id"] == defect["scene_id"] and i["decision"] != "accept" for i in review["items"])
        print("Контрольный дефект: " + ("ОБНАРУЖЕН" if detected else "ПРОПУЩЕН критиком; тест обнаружения не пройден"))
        if not detected:
            return 3
        plan = json.loads(final_plan(current).read_text(encoding="utf-8"))
        if control_caption_remains(defect, plan):
            print("Контрольная подпись осталась в плане. Нужна проверка человеком, видео не собираем.")
            return 2
    if args.live and not args.no_short:
        make_short(current, video)
    return 0 if status in ("accepted", "demo_accepted") else 2


if __name__ == "__main__":
    sys.exit(main())
