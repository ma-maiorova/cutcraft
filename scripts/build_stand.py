"""Сборка стенда для Hugging Face Space (Docker): три файла для загрузки в репозиторий Space.

  python3 scripts/build_stand.py output/stand            из чистого commit
  python3 scripts/build_stand.py output/stand --allow-dirty

В папке появляются README.md (карточка Space), Dockerfile и app.tar.gz. В архив попадает только белый список:
код сервиса и цикла, промпты, схемы, форма и два открытых комплекта Артёма. Интервью Штерна (data/catalog.json,
data/frames, data/transcript.json), media, output, .env и тесты на стенд не попадают. Архив воспроизводим:
одинаковый commit даёт одинаковый SHA-256.
Секреты задаются в настройках Space: OPENROUTER_API_KEY и CUTCRAFT_ACCESS_CODE. Порядок — deploy/huggingface/README.md.
"""
import argparse
import gzip
import hashlib
import io
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from contracts import ContractError, require  # noqa: E402
from scripts.source_bundle import verify  # noqa: E402

TEMPLATES = ROOT / "deploy/huggingface"
FILES = ["contracts.py", "evaluation.py", "main.py", "model_client.py", "planner.py", "render.py", "reviewer.py",
         "run_context.py", "runtime_protocols.py", "service.py", "scripts/source_bundle.py"]
FOLDERS = ["prompts", "schemas", "web"]
OPEN_SOURCES = ["open-culture-voices", "wikimania-free-knowledge"]
FORBIDDEN = ("data/catalog.json", "data/frames/", "data/transcript.json", "media/", "output/", ".env")


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()


def collect():
    """Пути относительно корня репозитория, по алфавиту."""
    paths = [ROOT / f for f in FILES]
    for folder in FOLDERS:
        paths += [p for p in (ROOT / folder).rglob("*") if p.is_file()]
    for source_id in OPEN_SOURCES:
        verify(ROOT / "data/sources" / source_id)  # комплект целиком совпадает со своим manifest
        paths += [p for p in (ROOT / "data/sources" / source_id).rglob("*") if p.is_file()]
    names = sorted({p.relative_to(ROOT).as_posix() for p in paths
                    if "__pycache__" not in p.parts and p.name != ".DS_Store" and p.suffix != ".pyc"})
    bad = [n for n in names if n.startswith(FORBIDDEN) or "/.env" in n]
    require(not bad, f"В стенд попадают закрытые файлы: {', '.join(bad)}")
    return names


def archive(names):
    """tar.gz без времени, владельцев и прав окружения: архив зависит только от содержимого."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in names:
            data = (ROOT / name).read_bytes()
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            tar.addfile(info, io.BytesIO(data))
    packed = io.BytesIO()
    with gzip.GzipFile(fileobj=packed, mode="wb", mtime=0, compresslevel=9) as gz:
        gz.write(raw.getvalue())
    return packed.getvalue()


def build(dest, *, allow_dirty=False):
    dest = Path(dest)
    revision = git("rev-parse", "HEAD")
    dirty = git("status", "--porcelain") != ""
    require(allow_dirty or not dirty, "Есть незакоммиченные правки: закоммитьте их или передайте --allow-dirty")
    names = collect()
    data = archive(names)
    label = revision + ("-dirty" if dirty else "")
    values = {"revision": label, "short": label[:12], "files": str(len(names)),
              "sha256": hashlib.sha256(data).hexdigest(), "sources": ", ".join(OPEN_SOURCES)}
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "app.tar.gz").write_bytes(data)
    for template in ("Dockerfile", "README.md"):
        text = (TEMPLATES / f"{template}.template").read_text(encoding="utf-8")
        for key, value in values.items():
            text = text.replace("{{" + key + "}}", value)
        require("{{" not in text, f"{template}: не все поля шаблона заполнены")
        (dest / template).write_text(text, encoding="utf-8")
    return values


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dest", type=Path)
    parser.add_argument("--allow-dirty", action="store_true", help="собрать из рабочей копии с правками")
    args = parser.parse_args(argv)
    try:
        values = build(args.dest, allow_dirty=args.allow_dirty)
    except (ContractError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Ошибка: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Стенд {values['short']}: {values['files']} файлов, app.tar.gz SHA-256 {values['sha256']}")
    print(f"Загрузить в Space: {args.dest / 'README.md'}, {args.dest / 'Dockerfile'}, {args.dest / 'app.tar.gz'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
