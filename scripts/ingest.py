"""Подготовить каталог CutCraft из локального видео с речью."""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from contracts import MIN_SHORT_SECONDS, number, validate_catalog, words_text

MIN_PHRASE = 6
MAX_PHRASE = 16
PAUSE = 0.6


class IngestError(ValueError):
    pass


def media_command(*args):
    try:
        return subprocess.run(args, check=True, capture_output=True, text=True).stdout
    except subprocess.CalledProcessError as exc:
        raise IngestError(f"{args[0]}: {exc.stderr.strip()}") from exc


def ffmpeg(*args):
    media_command("ffmpeg", "-nostdin", "-v", "error", *args)


def source_duration(video):
    probe = json.loads(media_command(
        "ffprobe", "-v", "error", "-show_entries",
        "stream=codec_type:stream_disposition=attached_pic:format=duration", "-of", "json", str(video),
    ))
    streams = probe.get("streams", [])
    if not any(s["codec_type"] == "video" and not s["disposition"]["attached_pic"] for s in streams):
        raise IngestError("В исходнике нет видеодорожки")
    if not any(s["codec_type"] == "audio" for s in streams):
        raise IngestError("В исходнике нет аудиодорожки для распознавания речи")
    duration = float(probe.get("format", {}).get("duration", 0))
    if not number(duration) or duration <= 0:
        raise IngestError("Не удалось определить длительность видео")
    return duration


def transcribe(video, audio, model, language, *, beam_size=5):
    try:
        import numpy as np
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise IngestError("Установите зависимости: pip install -r requirements-ingest.txt") from exc

    ffmpeg("-i", str(video), "-map", "0:a:0", "-af", "aresample=async=1:first_pts=0",
           "-ac", "1", "-ar", "16000", "-f", "f32le", str(audio))
    # ffmpeg уже декодировал аудио для Whisper. Массив отсчётов обходится без повторного декодирования в PyAV.
    samples = np.fromfile(audio, dtype="<f4")
    audio.unlink()
    if not samples.size:
        raise IngestError("В аудиодорожке нет отсчётов")
    whisper = WhisperModel(model, device="cpu", compute_type="int8")
    segments, info = whisper.transcribe(samples, beam_size=beam_size, language=language, word_timestamps=True, vad_filter=True)
    transcript = {"model": model, "language": info.language, "duration": info.duration,
                  "segments": [{"start": s.start, "end": s.end, "text": s.text,
                                "words": [{"start": w.start, "end": w.end, "word": w.word} for w in s.words or ()]}
                               for s in segments]}
    return transcript


def timed_words(transcript, duration):
    """Убирает перекрытия и округляет таймкоды до миллисекунд."""
    previous_end = 0
    for segment in transcript["segments"]:
        for item in segment["words"]:
            start, end, word = item["start"], item["end"], item["word"]
            if not (number(start) and number(end) and 0 <= start <= end):
                raise IngestError("Неверные таймкоды в транскрипте")
            if not isinstance(word, str) or not word.strip() or start >= duration:
                continue
            start = max(previous_end, min(round(start, 3), duration))
            end = max(start, min(round(end, 3), duration))
            yield {"start": start, "end": end, "word": word}
            previous_end = end


def speech_fragments(words):
    """Выбирает границы между словами по паузам, пунктуации и длительности."""
    first = 0
    while first < len(words):
        end_of_sentence = None
        last = first + 1
        while last < len(words):
            word, following = words[last - 1], words[last]
            length = word["end"] - words[first]["start"]
            pause = following["start"] - word["end"]
            if length > 0 and pause >= PAUSE:
                break
            if length > 0 and word["word"].rstrip().rstrip("\"'»”)]").endswith((".", "!", "?", "…")):
                if length >= MIN_PHRASE:
                    break
                end_of_sentence = last
            if length > 0 and following["end"] - words[first]["start"] > MAX_PHRASE:
                last = end_of_sentence or last
                break
            last += 1
        if words[last - 1]["end"] > words[first]["start"]:
            yield words[first:last]
        first = last


def extract_assets(video, folder, ident, start, end):
    clip = folder / "clips" / f"{ident}.mp4"
    ffmpeg("-ss", str(start), "-i", str(video), "-t", f"{end - start:.6f}",
           "-map", "0:V:0", "-map", "0:a:0",
           "-vf", "scale=w='min(iw,640)':h='min(ih,360)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "24",
           "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(clip))

    return clip.relative_to(folder).as_posix(), extract_frames(video, folder, ident, start, end)


def extract_frames(video, folder, ident, start, end):
    try:
        from PIL import Image, ImageChops, ImageStat
    except ImportError as exc:
        raise IngestError("Установите зависимости: pip install -r requirements-ingest.txt") from exc

    frames, samples = [], []
    for index, fraction in enumerate((0.25, 0.75), 1):
        frame = folder / "frames" / f"{ident}_{index}.jpg"
        timestamp = start + min((end - start) * fraction, max(0, end - start - 0.12))
        ffmpeg("-ss", f"{timestamp:.6f}", "-i", str(video), "-map", "0:V:0", "-frames:v", "1",
               "-vf", "scale=w='min(iw,768)':h=-2", "-q:v", "3", str(frame))
        if not frame.is_file():
            raise IngestError(f"Не удалось извлечь кадр {ident} на {timestamp:.2f} с")
        frames.append(frame)
        with Image.open(frame) as image:
            samples.append(image.convert("RGB").resize((64, 64)))
    difference = max(ImageStat.Stat(ImageChops.difference(*samples)).mean)
    if difference < 18:
        frames.pop().unlink()
    return [frame.relative_to(folder).as_posix() for frame in frames]


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def ingest(video, destination, *, model="large-v3-turbo", language=None, transcript_path=None, min_duration=MIN_SHORT_SECONDS, studio_mode=False):
    if not video.is_file():
        raise IngestError(f"Не найдено видео: {video}")
    if destination.exists():
        raise IngestError(f"Папка уже существует: {destination}. Укажите другой --out")
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise IngestError(f"Не найден {tool}")
    duration = source_duration(video)
    if duration < min_duration:
        raise IngestError(f"Исходник короче {min_duration} секунд")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ingest-", dir=destination.parent) as temporary:
        folder = Path(temporary)
        if transcript_path:
            transcript = json.loads(transcript_path.read_text(encoding="utf-8"))
        elif studio_mode:
            # Release Whisper and its native allocations before rendering on small hosts.
            from concurrent.futures import ProcessPoolExecutor
            with ProcessPoolExecutor(max_workers=1) as pool:
                transcript = pool.submit(transcribe, video, folder / "speech.f32", model, language,
                                         beam_size=1).result()
        else:
            print(f"Распознаём речь: {video.name}", flush=True)
            transcript = transcribe(video, folder / "speech.f32", model, language)
        fragments = list(speech_fragments(list(timed_words(transcript, duration))))
        if not fragments or fragments[-1][-1]["end"] - fragments[0][0]["start"] < min_duration - 1e-9:
            raise IngestError(f"От первой до последней реплики должно пройти минимум {min_duration} секунд")

        print(f"Готовим каталог: {len(fragments)} фрагментов", flush=True)
        (folder / "frames").mkdir()
        if not studio_mode:
            (folder / "clips").mkdir()
        segments = []
        for index, words in enumerate(fragments, 1):
            ident = f"s{index}"
            start, end = words[0]["start"], words[-1]["end"]
            segment = {"segment_id": ident, "start": start, "end": end,
                       "transcript": words_text(words), "words": words}
            if studio_mode:
                segment["frame_paths"] = extract_frames(video, folder, ident, start, end)
            else:
                segment["clip_path"], segment["frame_paths"] = extract_assets(video, folder, ident, start, end)
            segments.append(segment)

        video_name = "source" + video.suffix.lower()
        catalog = {"schema_version": "1.1", "source_duration": duration, "assets_are_real": True,
                   "language": transcript["language"], "video_path": video_name,
                   "transcript_path": "transcript.json", "segments": segments}
        validate_catalog(catalog)
        shutil.copyfile(video, folder / video_name)
        write_json(folder / "transcript.json", transcript)
        write_json(folder / "catalog.json", catalog)
        folder.rename(destination)
    return destination / "catalog.json"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path, help="локальное видео с аудиодорожкой")
    parser.add_argument("--out", type=Path, help="новая папка для каталога и медиа (по умолчанию data/prepared/<имя>)")
    parser.add_argument("--model", default="large-v3-turbo", help="модель faster-whisper или путь к ней")
    speech = parser.add_mutually_exclusive_group()
    speech.add_argument("--language", help="язык речи, например ru или en (по умолчанию определяется автоматически)")
    speech.add_argument("--transcript", type=Path, help="пословный транскрипт Whisper, ранее снятый с того же видео")
    args = parser.parse_args(argv)
    output = args.out or ROOT / "data" / "prepared" / args.video.stem
    try:
        catalog = ingest(args.video, output, model=args.model, language=args.language, transcript_path=args.transcript)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(f"Каталог не подготовлен: {exc}", file=sys.stderr)
        return 1
    print(f"Каталог: {catalog.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
