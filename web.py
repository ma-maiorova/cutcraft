"""CutCraft studio with prepared sources and per-run OpenRouter credentials."""
import base64
from collections import deque
from html import escape
from functools import lru_cache
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")
import gradio as gr

from contracts import MIN_SHORT_SECONDS, SHORT_DURATION_LABEL
from scripts.source_bundle import read, verify
from studio import ROOT, SOURCES, MAX_SIZE, FORMATS, ORIGINALS

AVAILABLE = {key: title for key, title in SOURCES.items()
             if (ROOT / "media" / ORIGINALS[key]).is_file() and
             (ROOT / "data/sources" / key / "source-manifest.json").is_file()}
FIRST = next(iter(AVAILABLE), None)
STARTS = deque()


def timecode(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes:02}:{seconds:02}"


# Only public media are served outside the blocked project tree.
LIBRARY = tempfile.TemporaryDirectory(prefix="cutcraft-library-")
KEY_MENU_JS = """
const menu = element.closest('#key-menu');
const toggle = document.getElementById('key-toggle');
let field;
const clear = menu.querySelector('.key-clear');
menu.popover = 'auto';

function positionMenu() {
    const rect = toggle.getBoundingClientRect();
    menu.style.top = Math.max(12, rect.bottom + 10) + 'px';
    menu.style.right = Math.max(16, Math.min(innerWidth - rect.right, innerWidth - 360)) + 'px';
}
function syncKey() {
    const filled = field.value.trim().length > 0;
    toggle.classList.toggle('has-key', filled);
    toggle.setAttribute('aria-label', filled ? 'OpenRouter, ключ введён' : 'Ключ OpenRouter');
    clear.disabled = !filled;
}
menu.addEventListener('toggle', event => {
    if (event.newState === 'open') {
        field = menu.querySelector('input');
        field.setAttribute('aria-label', 'API-ключ OpenRouter');
        field.autocomplete = 'off';
        syncKey();
        positionMenu();
        field.focus({preventScroll:true});
        window.addEventListener('resize', positionMenu);
    } else {
        window.removeEventListener('resize', positionMenu);
    }
});
menu.addEventListener('input', syncKey);
menu.addEventListener('keydown', event => {
    if (event.key === 'Enter' && event.target === field) {
        event.preventDefault();
        menu.hidePopover();
        toggle.focus();
    }
});
clear.addEventListener('click', () => {
    field.value = '';
    field.dispatchEvent(new Event('input', {bubbles:true}));
    field.focus();
});
"""

PLAYER_JS = """
let current = null, dispose = null;
async function syncFrames() {
    const reel = element.querySelector('.frames-player');
    if (reel === current) return;
    if (dispose) dispose();
    current = reel;
    if (!reel) return;
    const audio = reel.querySelector('audio'), image = reel.querySelector('img');
    const note = reel.querySelector('.frames-loading');
    const abort = new AbortController();
    let url = null, raf = 0, last = -1;
    dispose = () => {
        abort.abort();
        audio.pause();
        cancelAnimationFrame(raf);
        if (url) URL.revokeObjectURL(url);
    };
    try {
        const response = await fetch(reel.dataset.frames, {signal:abort.signal});
        if (!response.ok) throw Error();
        const bytes = new Uint8Array(await response.arrayBuffer());
        if (abort.signal.aborted) return;
        const ends = [0];
        for (let i=1; i<bytes.length; i++) {
            if (bytes[i-1] === 255 && bytes[i] === 217) ends.push(i+1);
        }
        if (ends.length < 2) throw Error();
        function draw() {
            if (abort.signal.aborted) return;
            const n = Math.min(ends.length-2, Math.floor(audio.currentTime*10));
            if (n === last) return;
            last = n;
            const frame = bytes.subarray(ends[n], ends[n+1]);
            if (url) URL.revokeObjectURL(url);
            url = URL.createObjectURL(new Blob([frame], {type:'image/jpeg'}));
            image.src = url;
        }
        function tick() {
            draw();
            if (!audio.paused && reel.isConnected) raf = requestAnimationFrame(tick);
        }
        audio.onplay = () => {cancelAnimationFrame(raf);tick();};
        audio.onseeked = audio.ontimeupdate = draw;
        image.onclick = () => audio.paused ? audio.play() : audio.pause();
        reel.querySelector('button').onclick = () => document.fullscreenElement ?
            document.exitFullscreen() : reel.requestFullscreen();
        note.hidden = true;
        audio.hidden = false;
        draw();
    } catch (error) {
        if (!abort.signal.aborted) note.textContent = 'Не удалось загрузить кадры. Загрузите файл ещё раз.';
    }
}
new MutationObserver(syncFrames).observe(element, {childList:true, subtree:true});
syncFrames();

const behavior = matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth';
function selectShot(shot, force = false) {
    const track = shot.parentElement;
    const previous = track.querySelector('[aria-pressed=true]');
    if (previous === shot && !force) return;
    const reel = track.closest('.reel');
    previous?.setAttribute('aria-pressed', 'false');
    shot.setAttribute('aria-pressed', 'true');
    for (const quote of reel.querySelectorAll('.quote')) {
        quote.hidden = quote.dataset.index !== shot.dataset.index;
    }
    const bounds = track.getBoundingClientRect();
    const frame = shot.getBoundingClientRect();
    if (frame.left < bounds.left || frame.right > bounds.right) {
        track.scrollBy({left: frame.left - bounds.left - (bounds.width - frame.width) / 2, behavior});
    }
}
function sync({target: player, type}) {
    if (player.tagName !== 'VIDEO') return;
    const track = player.closest('.reel')?.querySelector('.timeline');
    if (!track) return;
    if (type === 'loadedmetadata') track.scrollLeft = 0;
    // Keep the preceding line visible during short pauses between speakers.
    let shot = track.firstElementChild;
    while (shot.nextElementSibling && Number(shot.nextElementSibling.dataset.start) <= player.currentTime) {
        shot = shot.nextElementSibling;
    }
    selectShot(shot, type !== 'timeupdate');
}
for (const event of ['timeupdate', 'seeked', 'loadedmetadata', 'play']) {
    element.addEventListener(event, sync, true);
}
element.addEventListener('click', event => {
    const arrow = event.target.closest('.scroll-shots');
    if (arrow) {
        const track = arrow.parentElement.querySelector('.timeline');
        track.scrollBy({left: Number(arrow.dataset.direction) * track.clientWidth * .85, behavior});
        return;
    }
    const shot = event.target.closest('.shot');
    if (!shot) return;
    const player = shot.closest('.reel').querySelector('video');
    if (player) player.currentTime = Number(shot.dataset.start);
    selectShot(shot, true);
});
"""


def player(path, poster=""):
    url = "./gradio_api/file=" + quote(str(path))
    cover = f' poster="{poster}"' if poster else ""
    return f'<video{cover} controls playsinline preload="metadata" aria-label="Исходное видео" src="{url}"></video>'


@lru_cache(maxsize=len(SOURCES) * 10)
def extra_thumbnail(video, timestamp):
    return subprocess.check_output([
        "ffmpeg", "-v", "error", "-ss", str(timestamp), "-i", str(video),
        "-frames:v", "1", "-vf", "scale=240:-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"
    ], timeout=15)


def upload_preview(path, safari, *, result=False):
    """Safari can decode sound but paint black video. Give it independently decoded frames."""
    fmt = FORMATS.get(path.suffix.lower())
    if not fmt or (not result and not 0 < path.stat().st_size <= MAX_SIZE):
        return '<div class="blank">Выберите MP4, MOV или WebM до 100 МиБ.</div>'
    if not safari:
        return f'<div class="reel upload-preview">{player(path)}</div>'
    frames = path.with_name(path.name + ".frames.mjpg")
    audio = path.with_name(path.name + ".sound.m4a")
    if not frames.is_file() or not audio.is_file():
        try:
            with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
                duration = float(subprocess.check_output([
                    "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", fmt, "-i", str(path),
                    "-show_entries", "format=duration", "-of", "csv=p=0"
                ], stderr=subprocess.DEVNULL, timeout=12))
                if not result and not MIN_SHORT_SECONDS <= duration <= 300:
                    return f'<div class="blank">Длина исходника должна быть от {MIN_SHORT_SECONDS} секунд до 5 минут.</div>'
                images, sound = Path(tmp) / "frames.mjpg", Path(tmp) / "sound.m4a"
                subprocess.run([
                    "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                    "-f", fmt, "-threads", "2", "-i", str(path),
                    "-map", "0:V:0", "-map_metadata", "-1", "-t", "300", "-vf",
                    "fps=10,scale=480:480:force_original_aspect_ratio=decrease",
                    "-q:v", "8", "-threads", "2", "-f", "mjpeg", str(images),
                    "-map", "0:a:0", "-map_metadata", "-1", "-t", str(duration), "-ac", "2",
                    "-af", "aresample=async=1:first_pts=0,apad",
                    "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(sound)
                ], check=True, timeout=100, stderr=subprocess.DEVNULL)
                sound.replace(audio)
                images.replace(frames)
        except (OSError, ValueError, subprocess.SubprocessError):
            return '<div class="blank">Не удалось подготовить предпросмотр. Проверьте видео и звук.</div>'
    with frames.open("rb") as stream:
        first = stream.read(256 * 1024).partition(b"\xff\xd9")[0] + b"\xff\xd9"
    cover = base64.b64encode(first).decode()
    return f"""<div class="reel frames-player" data-frames="./gradio_api/file={quote(str(frames))}">
        <img alt="Исходное видео" src="data:image/jpeg;base64,{cover}">
        <div class="frames-loading">Загружаем предпросмотр…</div>
        <audio hidden controls preload="metadata" src="./gradio_api/file={quote(str(audio))}"></audio>
        <button type="button" aria-label="Во весь экран">⛶</button>
    </div>"""


def safari_browser(request):
    agent = request.headers.get("user-agent", "") if request else ""
    return "Safari/" in agent and "Chrome/" not in agent and "Chromium/" not in agent


def preview(source, uploaded=None, safari=False):
    if source == "upload":
        if uploaded:
            path = Path(uploaded).resolve()
            if path.is_file() and path.is_relative_to(Path(gr.utils.get_upload_folder()).resolve()):
                return upload_preview(path, safari)
        return """<div class="blank"><strong>Загрузите видео с речью</strong>
            <span>Здесь появится исходная запись</span></div>"""
    if source not in AVAILABLE:
        raise ValueError("Неизвестный пример")
    base = ROOT / "data/sources" / source
    manifest, catalog, _ = verify(base)
    author = {"shtern_big_bang": "НаукаPRO · YouTube",
              "ryazan-post": "Телекомпания «Город» · CC BY 3.0",
              "open-culture-voices": "Creative Commons · CC BY 3.0"}[source]
    credit = f'<a target="_blank" rel="noopener" href="{escape(manifest["source_url"])}">{author} ↗</a>'
    video = Path(LIBRARY.name) / ORIGINALS[source]
    cover = ""
    frames = []
    quotes = []
    segments = list(catalog["segments"])
    if video.is_file():
        # Includes introductions and closing credits excluded from the editing dataset.
        segments.extend(read(ROOT / "data/studio/preview-extras.json").get(source, []))
        segments.sort(key=lambda item: item["start"])
    for index, segment in enumerate(segments):
        if "frame_paths" in segment:
            data = (base / segment["frame_paths"][0]).read_bytes()
        else:
            data = extra_thumbnail(video, (segment["start"] + segment["end"]) / 2)
        image = "data:image/jpeg;base64," + base64.b64encode(data).decode()
        if index == 0:
            cover = image
        start = timecode(segment["start"])
        end = timecode(segment["end"])
        frames.append(f"""
            <button type="button" class="shot" aria-label="Фрагмент с {start}"
                data-start="{segment['start']}" data-index="{index}"
                aria-pressed="{str(index == 0).lower()}">
              <img src="{image}" alt=""><span>{start}</span>
            </button>""")
        quotes.append(f"""
            <div class="quote" data-index="{index}" {"hidden" if index else ""}><time>{start} – {end}</time>
              <p lang="{segment.get('language', 'en' if source == 'open-culture-voices' else 'ru')}">{escape(segment["transcript"])}</p></div>""")
    media = player(video, cover) if video.is_file() else '<p class="missing">Доступны только кадры и текст.</p>'
    return f"""<section class="viewer">
        <div class="credits"><h2>{escape(SOURCES[source])}</h2>
        {credit}</div>
        <div class="reel" role="group" aria-label="Фрагменты видео">{media}
          <div class="timeline-row">
            <button type="button" class="scroll-shots" data-direction="-1" aria-label="Листать влево"></button>
            <div class="timeline">{"".join(frames)}</div>
            <button type="button" class="scroll-shots" data-direction="1" aria-label="Листать вправо"></button>
          </div>
          {"".join(quotes)}
        </div></section>"""


def message(text, kind=""):
    return f'<div class="status {kind}" role="status">{escape(text)}</div>'


def progress(work):
    if (work / "rendering").exists():
        return "Собираем вертикальный ролик с субтитрами…"
    if (work / "run").exists():
        try:
            last = read(work / "run/events.json")["events"][-1]
            return {"input": "Монтажёр подбирает фрагменты…", "plan_check": "Критик сверяет цитаты и кадры…",
                    "review": "Анализируем замечания критика…", "revise": "Проверяем исправления…",
                    "revision_check": "Критик проверяет исправленные сцены…"}.get(last["stage"], "Готовим отчёт…")
        except (OSError, ValueError, IndexError):
            return "Проверяем источник…"
    if (work / "speech").exists():
        return "Whisper распознаёт речь. Готовим фрагменты и кадры…"
    return "Проверяем видео и звук…"


def launch_worker(work, api_key):
    # A process group allows a timeout to stop ffmpeg descendants as well.
    proc = subprocess.Popen([sys.executable, str(ROOT / "studio.py"), str(work)], start_new_session=True,
                            env={**os.environ, "OPENROUTER_API_KEY": api_key})
    try:
        until = time.monotonic() + 900
        last = None
        while proc.poll() is None:
            if time.monotonic() >= until:
                raise TimeoutError
            stage = progress(work)
            if stage != last:
                yield stage
                last = stage
            time.sleep(.5)
        if proc.returncode:
            raise RuntimeError("worker failed")
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()


def movie_preview(movie, safari, component):
    # The worker directory disappears after the final yield. Cache only public media.
    path = Path(component.move_resource_to_block_cache(movie))
    if not safari:
        return player(path).replace("Исходное видео", "Готовый шортс")
    html = upload_preview(path, True, result=True)
    for suffix in (".frames.mjpg", ".sound.m4a"):
        asset = path.with_name(path.name + suffix)
        if asset.is_file():
            component.temp_files.add(str(asset))
    return html.replace("Исходное видео", "Готовый шортс")


REPORT_JS = """
element.addEventListener("click", event => {
    const button = event.target.closest("button[data-report]");
    if (!button) return;
    const bytes = Uint8Array.from(atob(button.dataset.report), ch => ch.charCodeAt(0));
    const url = URL.createObjectURL(new Blob([bytes], {type: "text/html;charset=utf-8"}));
    window.open(url, "_blank", "noopener,noreferrer");
    setTimeout(() => URL.revokeObjectURL(url), 60000);
});
"""


def report_button(work):
    # The temporary job directory is removed as soon as the callback finishes.
    data = base64.b64encode((work / "public/report.html").read_bytes()).decode("ascii")
    return gr.update(visible=True, value=f'<button type="button" data-report="{data}">HTML-отчёт ↗</button>')


def submit(source, uploaded, task, api_key, *, safari, component):
    def reset(status, busy=False):
        return (status, gr.update(visible=True), gr.update(visible=False, value=None),
                gr.update(visible=False, value=None), gr.update(visible=False, value=None),
                gr.update(interactive=not busy), "")

    task = (task or "").strip()
    if len(task) > 4000:
        yield reset(message("Сократите задание до 4000 символов.", "bad"))
        return
    path = None
    if source == "upload":
        path = Path(uploaded).resolve() if uploaded else None
        if not path or not path.is_file() or not path.is_relative_to(Path(gr.utils.get_upload_folder()).resolve()):
            yield reset(message("Сначала загрузите видео.", "bad"))
            return
    elif source not in AVAILABLE:
        yield reset(message("Выберите видео из библиотеки.", "bad"))
        return
    api_key = (api_key or "").strip()
    if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key or len(api_key) > 512:
        yield reset(message("Введите API-ключ в меню OpenRouter вверху страницы.", "bad"))
        return
    now = time.monotonic()
    while STARTS and STARTS[0] < now - 86400:
        STARTS.popleft()
    if len(STARTS) >= int(os.getenv("CUTCRAFT_DAILY_RUNS", "12")):
        yield reset(message("Лимит запусков на сегодня исчерпан.", "bad"))
        return
    STARTS.append(now)
    yield reset(message("Начинаем монтаж…", "busy"), True)
    with tempfile.TemporaryDirectory(prefix="cutcraft-") as tmp:
        work = Path(tmp)
        request = dict(source=source, task=task, demo=False, upload=str(path) if path else None)
        (work / "request.json").write_text(json.dumps(request), encoding="utf-8")
        try:
            for stage in launch_worker(work, api_key):
                yield (message(stage, "busy"),) + (gr.skip(),) * 6
            result = read(work / "result.json")
        except TimeoutError:
            yield reset(message("Превышено время обработки. Попробуйте более короткое видео.", "bad"))
            return
        except (ValueError, OSError, RuntimeError):
            yield reset(message("Не удалось завершить запуск. Попробуйте позже.", "bad"))
            return
        if "error" in result:
            if result.get("partial"):
                values = list(reset(message(result["error"] + " В отчёте доступен промежуточный план.", "bad")))
                values[4] = report_button(work)
                yield tuple(values)
            else:
                yield reset(message(result["error"], "bad"))
            return
        yield result_view(work, result, safari, component)


def result_view(work, result, safari, component):
    run = work / "run"
    movie = str(run / result["video"]) if result["video"] else None
    status = {"accepted": "Критик принял монтаж.",
              "needs_human_review": "Черновик. Проверяющий оставил замечания."}[result["status"]]
    if not movie:
        status = "Не удалось собрать MP4. Монтажный план и отчёт доступны."
    warning = result["status"] == "needs_human_review" or not movie
    history = read(run / "history.json")
    if result["status"] == "needs_human_review":
        issues = [item["issue"] for item in history[-1]["review"]["items"] if item["issue"]]
        if issues:
            status += " " + issues[0][:300]
    scenes = history[-1]["plan"]["scenes"]
    segments = read(run / "input.json")["catalog"]["segments"]
    rows = []
    for i, scene in enumerate(scenes, 1):
        start, end = scene["source_start"], scene["source_end"]
        parts = [part for part in segments if start <= part["start"] and part["end"] <= end
                 and not part["segment_id"].startswith("passage_")]
        lines = "".join(
            f'<li><time>{timecode(part["start"])}</time><span>{escape(part["transcript"])}</span></li>'
            for part in parts)
        if not lines:
            lines = f'<li><time>{timecode(start)}</time><span>{escape(scene["source_quote"])}</span></li>'
        rows.append(f'<div class="scene"><b>{i:02}</b><span>{escape(scene["caption"])}</span>'
                    f'<small>{start:.1f} – {end:.1f} с · {end-start:.1f} с</small></div>'
                    f'<ol class="scene-lines">{lines}</ol>')
    summary = "Одна сцена без склеек" if len(scenes) == 1 else f"{len(scenes)} сцены"
    return (message(status, "warn" if warning else "ok"), gr.update(visible=not movie),
           gr.update(visible=bool(movie), value=movie_preview(movie, safari, component) if movie else None),
           gr.update(visible=bool(movie), value=movie),
           report_button(work), gr.update(interactive=True),
           f'<div class="scenes"><h3>Монтажный план · {summary}</h3>' + "".join(rows) + "</div>")


def build():
    if not AVAILABLE:
        raise RuntimeError("Добавьте исходное видео библиотеки в media/")
    for key in AVAILABLE:
        original = ROOT / "media" / ORIGINALS[key]
        if original.is_file() and not original.is_symlink():
            shutil.copyfile(original, Path(LIBRARY.name) / original.name)
    with gr.Blocks(title="CutCraft · Монтаж", analytics_enabled=False, delete_cache=(600, 3600)) as app:
        gr.HTML("""
        <header class="mast">
          <svg class="wordmark" viewBox="0 0 284 44" role="img" aria-label="CutCraft">
            <g fill="currentColor">
              <path id="cutcraft-c" d="M37 17H26C25 12 23 10 19 10C13 10 11 15 11 22S13 34 19 34C23 34 26 31 26 27H37C36 37 29 43 19 43C7 43 0 35 0 22S7 1 19 1C29 1 36 7 37 17Z"/>
              <path d="M40 2H51V27Q51 34 57 34T63 27V2H74V27Q74 43 57 43T40 27Z"/>
              <path d="M76 2H108L105 11H97V42H86V11H76Z"/>
              <path fill="var(--cut)" d="M112 1H119L106 43H99Z"/>
              <use href="#cutcraft-c" x="116"/>
              <path fill-rule="evenodd" d="M156 2H174Q189 2 189 15Q189 23 182 26L191 42H179L172 28H167V42H156ZM167 11V20H173Q178 20 178 15.5T173 11Z"/>
              <path fill-rule="evenodd" d="M189 42L202 2H215L227 42H216L214 35H202L200 42ZM204 27H212L208 12Z"/>
              <path d="M227 2H254V11H238V19H252V28H238V42H227Z"/>
              <path d="M256 2H284V11H275.5V42H264.5V11H256Z"/>
            </g>
          </svg>
          <button type="button" id="key-toggle" popovertarget="key-menu" aria-label="Ключ OpenRouter">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                 stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M14 14a6 6 0 1 0-4-4L3 17v4h4v-3h3v-3h3z"/><circle cx="16" cy="8" r="1"/>
            </svg>OpenRouter<span class="key-check" aria-hidden="true">✓</span>
          </button>
          <button type="button" class="guide-toggle" popovertarget="studio-guide" aria-label="Как это работает">
            <span aria-hidden="true">?</span><b>Как это работает</b>
          </button>
          <div id="studio-guide" popover aria-label="Как создать шортс">
            <button type="button" popovertarget="studio-guide" popovertargetaction="hide" aria-label="Закрыть">×</button>
            <h2>Как создать шортс</h2>
            <ol>
              <li>Выберите запись из библиотеки или загрузите своё видео с речью.</li>
              <li>В библиотеке нажмите на кадр под плеером, чтобы послушать реплику и прочитать текст.</li>
              <li>Откройте меню OpenRouter вверху страницы, введите ключ и по желанию укажите тему. Нажмите «Создать шортс».</li>
              <li>Посмотрите результат, скачайте видео и откройте HTML-отчёт с разбором сцен.</li>
            </ol>
          </div>
        </header>""")
        with gr.Column(elem_id="key-menu", min_width=0):
            gr.HTML("""<h2>API-ключ OpenRouter</h2>
                       <p>Для обоих режимов. Ключ удалится при обновлении страницы.</p>""")
            api_key = gr.Textbox(label="API-ключ OpenRouter", type="password", container=False,
                                 placeholder="sk-or-…", elem_id="openrouter", interactive=True)
            gr.HTML("""
              <div class="key-actions">
                <button type="button" class="key-clear">Очистить</button>
                <button type="button" class="key-done" popovertarget="key-menu" popovertargetaction="hide">Готово</button>
              </div>""", js_on_load=KEY_MENU_JS)
        with gr.Row(elem_id="desk", equal_height=False):
            with gr.Column(scale=7, min_width=320, elem_id="outputpanel"):
                poster = gr.HTML(preview(FIRST), js_on_load=PLAYER_JS, elem_id="original")
                video = gr.HTML(visible=False, js_on_load=PLAYER_JS, elem_id="movie")
                with gr.Row(elem_id="downloads"):
                    download = gr.DownloadButton("Скачать MP4", visible=False, min_width=110)
                    report = gr.HTML(visible=False, js_on_load=REPORT_JS, min_width=110)
            with gr.Column(scale=4, min_width=320, elem_id="editor"):
                gr.HTML(f'<h1>Новый шортс</h1><p class="spec">1–3 сцены &nbsp; / &nbsp; {SHORT_DURATION_LABEL} секунд &nbsp; / &nbsp; 9:16</p>')
                mode = gr.Radio([("Из библиотеки", "library"), ("Своё видео", "upload")],
                                value="library", show_label=False, container=False, elem_id="modes")
                source = gr.Radio([(f"{v} · {timecode(verify(ROOT / 'data/sources' / k)[1]['source_duration'])}", k)
                                   for k, v in AVAILABLE.items()], value=FIRST, show_label=False,
                                  container=False, interactive=True, elem_id="source")
                file = gr.File(file_types=list(FORMATS), type="filepath", label="Видео с речью", visible=False, height=125, elem_id="upload")
                info = gr.HTML(
                    f'<p class="hint">MP4, MOV, WebM · {MIN_SHORT_SECONDS} с – 5 мин · до 100 МиБ.</p>'
                    '<p class="hint">Стенд передаёт в OpenRouter задание, текст и кадры. '
                    'Используются бесплатные модели.</p>', visible=False)
                task = gr.Textbox(label="Тема ролика", placeholder="Укажите тему или оставьте выбор монтажёру",
                                  lines=3, max_lines=6, interactive=True, elem_id="brief")
                library_button = gr.Button("Создать шортс", variant="primary", elem_id="make")
                live_button = gr.Button("Создать шортс", variant="primary", elem_id="make-live", visible=False)
                status = gr.HTML()
        scenes = gr.HTML()

        def switch(m, src, uploaded, request: gr.Request):
            upload = m == "upload"
            hidden = gr.update(visible=False, value=None)
            return (gr.update(visible=not upload), gr.update(visible=upload), gr.update(visible=upload),
                    gr.update(visible=True),
                    gr.update(visible=not upload), gr.update(visible=upload),
                    gr.update(value=preview("upload" if upload else src, uploaded, safari_browser(request)), visible=True),
                    hidden, hidden, hidden, "", "")

        for event in (mode.input, source.input):
            event(switch, [mode, source, file],
                  [source, file, info, task, library_button, live_button, poster, video, download, report, scenes, status],
                  queue=False, show_progress="hidden", api_visibility="private")

        def show_upload(uploaded, request: gr.Request):
            hidden = gr.update(visible=False, value=None)
            return gr.update(value=preview("upload", uploaded, safari_browser(request)), visible=True), hidden, hidden, hidden, "", ""

        upload_outputs = [poster, video, download, report, scenes, status]
        file.upload(show_upload, file, upload_outputs, concurrency_limit=1,
                    show_progress="minimal", show_progress_on=[poster], api_visibility="private")
        file.clear(lambda: show_upload(None, None), None, upload_outputs, queue=False,
                   show_progress="hidden", api_visibility="private")
        controls = [mode, source, file, task, api_key]

        def handle(key, uploaded, text, secret, request):
            try:
                for values in submit(key, uploaded, text, secret, safari=safari_browser(request), component=video):
                    if "interactive" in values[5]:
                        yield (*values, *[gr.update(interactive=values[5]["interactive"]) for _ in controls])
                    else:
                        yield (*values, *[gr.skip() for _ in controls])
            except Exception as exc:
                print("Studio error:", type(exc).__name__, flush=True)
                yield (message("Запуск прерван. Повторите попытку.", "bad"), *[gr.skip() for _ in range(4)],
                       gr.update(interactive=True), "", *[gr.update(interactive=True) for _ in controls])

        def library_job(src, text, secret, request: gr.Request):
            yield from handle(src, None, text, secret, request)

        def upload_job(uploaded, text, secret, request: gr.Request):
            yield from handle("upload", uploaded, text, secret, request)

        for button, callback, inputs, limit in (
            (library_button, library_job, [source, task, api_key], 1),
            (live_button, upload_job, [file, task, api_key], 1),
        ):
            button.click(None, js="() => document.querySelectorAll('#outputpanel video, #outputpanel audio').forEach(media => media.pause())",
                         queue=False, api_visibility="private")
            button.click(callback, inputs, [status, poster, video, download, report, button, scenes, *controls],
                         concurrency_limit=limit, trigger_mode="once", show_progress="minimal", show_progress_on=[status],
                         api_visibility="private")
    return app.queue(max_size=2, default_concurrency_limit=1, api_open=False)


if __name__ == "__main__":
    # Keep Gradio controls and the studio on the same palette in both OS modes.
    theme = gr.themes.Base(font=["system-ui", "sans-serif"], primary_hue="teal")
    theme.set(**{name: getattr(theme, name[:-5]) for name in vars(theme)
                 if name.endswith("_dark") and hasattr(theme, name[:-5])})
    build().launch(theme=theme, css=(ROOT / "studio.css").read_text(),
                   footer_links=[], run_history=False, max_file_size=MAX_SIZE,
                   allowed_paths=[LIBRARY.name], blocked_paths=[str(ROOT)], show_error=False, share=False)
