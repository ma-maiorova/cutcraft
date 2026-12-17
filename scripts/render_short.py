"""Превью шортса по итоговому плану запуска: 9:16, дословные субтитры снизу. Заголовки сцен доступны в монтажном плане.

Не входит в агентный цикл и не вызывает модели: собирает видео по уже готовому плану.
Нужны ffmpeg, Pillow (`pip install pillow`) и исходное видео (ссылка в data/SOURCE.md).

    python3 scripts/render_short.py --video ~/Downloads/shtern_big_bang.mp4
    python3 scripts/render_short.py --run output/RUN_ID --video ... --out short.mp4
"""
import argparse
import difflib
import json
import shutil
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from contracts import words_in_bounds

W, H = 1080, 1920
FONTS = ["/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
         "C:/Windows/Fonts/arialbd.ttf"]
RENDERABLE = ("accepted", "needs_human_review")


class RenderError(RuntimeError):
    """Видео не собрать: нет зависимостей, файлов или подходящего плана."""


def final_plan(run_dir):
    """Итоговый план — последний plan_N.json. plan_generated.json и прочие служебные копии не берём."""
    plans = [f for f in run_dir.glob("plan_*.json") if f.stem.split("_", 1)[1].isdigit()]
    if not plans:
        raise RenderError(f"В {run_dir} нет plan_N.json")
    return max(plans, key=lambda f: int(f.stem.split("_", 1)[1]))


def check_ready(run_dir, video, transcript, *, allow_demo=False):
    """Проверить всё до запуска ffmpeg, чтобы ошибка была понятной."""
    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8")).get("status")
    if status not in RENDERABLE and not (allow_demo and status == "demo_accepted"):
        raise RenderError(f"Запуск завершился статусом {status}: собирать нечего")
    if video is None or not Path(video).is_file():
        raise RenderError(f"Нет исходного видео: {video}")
    if transcript is not None and not Path(transcript).is_file():
        raise RenderError(f"Нет транскрипта: {transcript}")
    if shutil.which("ffmpeg") is None:
        raise RenderError("Не найден ffmpeg")
    try:
        import PIL  # noqa: F401
    except ImportError:
        raise RenderError("Нужен Pillow: pip install pillow") from None
    return status


def font(size):
    from PIL import ImageFont
    for path in FONTS:
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    raise RenderError("Не найден шрифт с кириллицей: добавьте путь в FONTS")


SUB_SIZE = 52
LINE_WIDTH = 900
# Avoid separating short function words from their complements.
ATTACH = set("""
в во на к ко с со у о об обо от ото по из из-за для до при без за под над про между через перед около ради среди кроме вдоль возле после из-под согласно благодаря
и а но или что как не ни же чтобы если это то
a an the in on at for to with from by of into about as and or but is are was were not onto our your my their its this these those
""".split())


def timed_tokens(seg, text):
    # Whisper can split one word into multiple pieces, e.g. Open + GLAM.
    tokens = []
    for word in seg:
        value = word["word"]
        if tokens and value and not value[0].isspace():
            tokens[-1]["word"] += value
            tokens[-1]["end"] = word["end"]
        else:
            tokens.append({**word, "word": value.strip()})
    if text is not None:
        raw = [item["word"] for item in tokens]
        fixed = text.split()
        # Apply corrections before wrapping, only at the aligned occurrence.
        for op, i, j, a, b in reversed(difflib.SequenceMatcher(a=raw, b=fixed).get_opcodes()):
            if op == "replace":
                tokens[i:j] = [dict(word=" ".join(fixed[a:b]), start=tokens[i]["start"], end=tokens[j-1]["end"])]
    return tokens


def break_penalty(left, right):
    if left[-1:].isdigit() and right[:1].islower():
        return 45
    if left.casefold() in ATTACH:
        return 65
    if left.istitle() and right.istitle() and left[-1].isalpha():
        return 10
    return 0


def layout(words, width):
    """Choose one or two balanced lines and score awkward breaks."""
    line = " ".join(words)
    if width(line) <= LINE_WIDTH:
        return 0, line
    candidates = []
    for i in range(1, len(words)):
        left, right = " ".join(words[:i]), " ".join(words[i:])
        a, b = width(left), width(right)
        if max(a, b) > LINE_WIDTH:
            continue
        cost = abs(a - b) / 80
        if min(i, len(words) - i) == 1:
            cost += 20
        cost += break_penalty(words[i-1], words[i])
        candidates.append((cost, left + "\n" + right))
    return min(candidates, default=(100, line))


def subtitle_chunks(words, start, end, text=None, size=7):
    """Minimise awkward line and cue breaks over the whole scene."""
    seg = [w for w in words if w["start"] >= start - 0.05 and w["end"] <= end + 0.05]
    tokens = timed_tokens(seg, text)
    if len(tokens) <= 1:
        if tokens:
            yield tokens[0]["word"], 0, end - start
        return
    width = lru_cache(maxsize=512)(font(SUB_SIZE).getlength)
    count = len(tokens)
    best = [None] * count + [(0, count, "")]
    for i in reversed(range(count)):
        choices = []
        for j in range(i + 1, min(i + size, count) + 1):
            if j < count and not max(start, tokens[i]["start"]) < tokens[j]["start"] < end:
                continue
            group = [t["word"] for t in tokens[i:j]]
            cost, lines = layout(group, width)
            duration = tokens[j-1]["end"] - tokens[i]["start"]
            cost += 5 + (len(group) - 5) ** 2 + 5 * max(0, duration - 3) ** 2
            # Give short phrases enough reading time even during fast speech.
            visible = (tokens[j]["start"] if j < count else end) - tokens[i]["start"]
            cost += 20 * max(0, 1.0 - visible) + 2 * max(0, len(lines) / 18 - visible)
            if len(group) == 1:
                cost += 35
            if j < count:
                cost += break_penalty(group[-1], tokens[j]["word"])
                if group[-1].endswith((".", "!", "?", "…")):
                    cost -= 16
                elif group[-1].endswith((",", ":", ";")):
                    cost -= 7
                elif tokens[j]["word"].casefold() in {"когда", "который", "потому", "чтобы", "because", "when"}:
                    cost -= 5
                if tokens[j]["start"] - tokens[j-1]["end"] >= .35:
                    cost -= 5
            for k in range(i, j-1):
                if tokens[k]["word"].endswith((".", "!", "?", "…")) or tokens[k+1]["start"] - tokens[k]["end"] >= .5:
                    cost += 24
            if best[j]:
                choices.append((cost + best[j][0], j, lines))
        best[i] = min(choices, default=None)
    i = 0
    while i < count:
        _, j, lines = best[i] or (0, count, " ".join(t["word"] for t in tokens[i:]))
        begin = 0 if i == 0 else tokens[i]["start"] - start
        finish = end - start if j == count else tokens[j]["start"] - start
        yield lines, begin, finish
        i = j


def text_png(path, text, width_px=W):
    from PIL import Image, ImageDraw
    lines = text.splitlines()
    face = font(SUB_SIZE)
    width = max(face.getlength(line) for line in lines)
    if width > LINE_WIDTH:
        face = font(max(1, int(SUB_SIZE * LINE_WIDTH / width)))
        width = max(face.getlength(line) for line in lines)
    line_h = int(face.size * 1.28)
    img = Image.new("RGBA", (W, line_h * len(lines) + 40))
    draw = ImageDraw.Draw(img)
    margin = (W - width) / 2 - 28
    draw.rounded_rectangle([margin, 0, W - margin, img.height], radius=22, fill=(0, 0, 0, 155))
    for i, line in enumerate(lines):
        draw.text((W / 2, 20 + (i + .5) * line_h), line, anchor="mm", font=face,
                  fill="white", stroke_width=2, stroke_fill="black")
    if width_px != W:
        img = img.resize((width_px, round(img.height * width_px / W)), Image.Resampling.LANCZOS)
    img.save(path)


def catalog_asset(data, key):
    name = data["catalog"].get(key)
    if name is None:
        return None
    catalog_path = data.get("catalog_path")
    if not catalog_path:
        raise RenderError("В input.json отсутствует путь к каталогу")
    base = (ROOT / catalog_path).resolve().parent
    path = (base / name).resolve()
    if not path.is_relative_to(base):
        raise RenderError(f"{key}: файл должен лежать внутри папки каталога")
    return path


def render(run_dir, video=None, transcript=None, out=None, log=print, *, allow_demo=False, compact=False):
    """Собрать short.mp4 по итоговому плану запуска. Возвращает путь к видео; при проблеме — RenderError."""
    run_dir = Path(run_dir)
    data = json.loads((run_dir / "input.json").read_text(encoding="utf-8"))
    segments = {s["segment_id"]: s for s in data["catalog"]["segments"]}
    plan_file = final_plan(run_dir)
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    video = Path(video) if video is not None else catalog_asset(data, "video_path")
    if any("words" not in segments[s["segment_id"]] for s in plan["scenes"]):
        transcript = Path(transcript) if transcript is not None else catalog_asset(data, "transcript_path")
        if transcript is None:
            if data["catalog"].get("schema_version") == "1.1" or (
                    data.get("catalog_path") and (ROOT / data["catalog_path"]).resolve() != ROOT / "data/catalog.json"):
                raise RenderError("Для сегментов без words укажите --transcript или transcript_path в каталоге")
            transcript = ROOT / "data/transcript.json"
    else:
        transcript = None
    status = check_ready(run_dir, video, transcript, allow_demo=allow_demo)
    if status == "needs_human_review":
        log("Внимание: план не принят проверяющим полностью (needs_human_review)")
    if status == "demo_accepted":
        log("ДЕМО: видео по фиксированному плану без ответов моделей")
    out = Path(out) if out else run_dir / ("short.demo.mp4" if status == "demo_accepted" else "short.mp4")
    words = []
    if transcript is not None:
        words = [w for s in json.loads(transcript.read_text(encoding="utf-8"))["segments"] for w in s["words"]]
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        clips = []
        for n, scene in enumerate(plan["scenes"], 1):
            start, end = scene["source_start"], scene["source_end"]
            inputs = []
            graph = ("[0:V:0]split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,"
                     "crop=1080:1920,setsar=1,boxblur=25[bg];"
                     "[b]scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1[fg];"
                     "[bg][fg]overlay=(W-w)/2:(H-h)/2[v0]")
            if compact:
                graph = ("[0:V:0]split[a][b];"
                         "[a]scale=90:160:force_original_aspect_ratio=increase,crop=90:160,"
                         "boxblur=4,scale=720:1280:flags=bilinear,setsar=1[bg];"
                         "[b]scale=720:1280:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1[fg];"
                         "[bg][fg]overlay=(W-w)/2:(H-h)/2[v0]")
            last = "v0"
            source = segments[scene["segment_id"]]
            if "words" in source:
                chunks = subtitle_chunks(words_in_bounds(source["words"], start, end), start, end)
            else:
                chunks = subtitle_chunks(words, start, end, source["transcript"])
            for k, (text, shown_from, shown_to) in enumerate(chunks, 1):
                text_png(tmp / f"sub{n}_{k}.png", text, 720 if compact else W)
                inputs += ["-i", str(tmp / f"sub{n}_{k}.png")]
                graph += f";[{last}][{k}:v]overlay=0:{966 if compact else 1450}:enable='gte(t,{shown_from:.4f})*lt(t,{shown_to:.4f})'[v{k}]"
                last = f"v{k}"
            clip = tmp / f"clip{n}.mp4"
            encoder = (["-preset", "ultrafast", "-threads", "1", "-crf", "23"] if compact
                       else ["-preset", "fast", "-crf", "20"])
            limits = ["-filter_complex_threads", "1", "-threads", "1"] if compact else []
            try:
                subprocess.run(["ffmpeg", "-v", "error", "-y", *limits, "-ss", str(start), "-to", str(end), "-i", str(video), *inputs,
                                "-filter_complex", graph, "-map", f"[{last}]", "-map", "0:a:0", "-c:v", "libx264", *encoder,
                                 "-r", "30", "-c:a", "aac", "-ar", "48000", "-ac", "2", str(clip)], check=True)
            except subprocess.CalledProcessError:
                raise RenderError(f"ffmpeg не смог собрать сцену {n}") from None
            clips.append(clip)
            log(f"Сцена {n}: {scene['segment_id']} {start}–{end} с — «{scene['caption']}»")
        (tmp / "list.txt").write_text("".join(f"file '{c}'\n" for c in clips))
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp / "list.txt"), "-c", "copy",
                            "-movflags", "+faststart", str(out)], check=True)
        except subprocess.CalledProcessError:
            raise RenderError("ffmpeg не смог склеить сцены") from None
    log(f"План {plan_file.name} → {out}")
    return out


def main():
    # Последний запуск по времени, включая output/presentation-*/current из scripts/demo.py.
    runs = sorted((ROOT / "output").glob("**/status.json"), key=lambda f: f.stat().st_mtime)
    parser = argparse.ArgumentParser(description="Превью шортса 9:16 по итоговому плану запуска")
    parser.add_argument("--run", type=Path, default=runs[-1].parent if runs else None,
                        help="папка запуска (по умолчанию последняя по времени, включая output/presentation-*/current)")
    parser.add_argument("--video", type=Path, help="исходное видео, если в каталоге нет video_path")
    parser.add_argument("--transcript", type=Path, help="транскрипт Whisper для сегментов без words")
    parser.add_argument("--out", type=Path, help="куда сохранить MP4 (по умолчанию <run>/short.mp4)")
    parser.add_argument("--allow-demo", action="store_true", help="разрешить сборку short.demo.mp4 из фиксированного плана")
    args = parser.parse_args()
    if args.run is None:
        sys.exit("Нет запусков в output/: сначала python3 main.py ...")
    try:
        render(args.run.resolve(), args.video, args.transcript, args.out, allow_demo=args.allow_demo)
    except (RenderError, OSError, ValueError, KeyError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
