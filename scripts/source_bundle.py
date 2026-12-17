"""Export a standalone live source for CutCraft, or verify its exact bytes."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contracts import SEGMENT_FIELDS, exact_fields, relative_path, require, validate_catalog
from reviewer import IMAGE_TYPES, MAX_IMAGE_BYTES, MAX_IMAGES, _looks_like

MANIFEST = "source-manifest.json"
META = ("source_id", "title", "source_url", "usage_note", "notes")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            checksum.update(chunk)
    return checksum.hexdigest()


def local_file(root, name):
    relative_path(name, "file")
    require(Path(name).as_posix() == name, f"Ненормализованный путь {name}")
    path = (root / name).resolve(strict=True)
    require(path.is_relative_to(root.resolve()) and path.is_file(), f"Недопустимый файл {name}")
    return path


def assets(base, catalog, dest=None):
    segments = catalog["segments"]
    sizes = sorted((len(s["frame_paths"]) for s in segments), reverse=True)
    require(sum(sizes[:3]) <= MAX_IMAGES, "Три сцены могут превысить лимит кадров")
    result = {}
    for name in sorted({p for s in segments for p in s["frame_paths"]}):
        path = local_file(base, name)
        mime = IMAGE_TYPES.get(Path(name).suffix.lower())
        require(mime and path.stat().st_size <= MAX_IMAGE_BYTES, f"Формат или размер {name}")
        data = path.read_bytes()
        require(_looks_like(mime, data), f"Неверная сигнатура {name}")
        if dest is not None:
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as f:
                f.write(data)
        result[name] = hashlib.sha256(data).hexdigest()
    return result


def verify(root):
    """Check a live bundle and return its manifest, catalog and public verification state."""
    m = read(local_file(root, MANIFEST))
    exact_fields(m, (*META, "schema_version", "catalog_file", "catalog_sha256",
                     "assets_are_real", "assets", "checks"))
    require(m["schema_version"] == "1.0" and m["assets_are_real"] is True, "Нужен live manifest 1.0")
    for key in ("title", "source_id", "usage_note"):
        require(isinstance(m[key], str) and m[key].strip(), f"Нужно поле {key}")
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", m["source_id"]), "Неверный source_id")
    require(m["source_url"] is None or isinstance(m["source_url"], str), "Неверный source_url")
    require(isinstance(m["notes"], str), "Неверные notes")
    path = local_file(root, m["catalog_file"])
    require(digest(path) == m["catalog_sha256"], "Изменился SHA-256 каталога")
    catalog = validate_catalog(read(path))
    require(catalog["schema_version"] == "1.0" and catalog["assets_are_real"], "Нужен live каталог 1.0")
    expected = {(Path(m["catalog_file"]).parent / name).as_posix(): sha
                for name, sha in assets(path.parent, catalog).items()}
    require(isinstance(m["assets"], list), "Нужен список assets")
    for item in m["assets"]:
        exact_fields(item, ("file", "sha256"))
        name = item["file"]
        require(isinstance(name, str) and name in expected and expected.pop(name) == item["sha256"],
                f"Лишний кадр или неверный SHA-256 {name}")
    require(not expected, "Пропущены кадры в manifest")
    ids = {s["segment_id"] for s in catalog["segments"]}
    require(isinstance(m["checks"], list), "Нужен список checks")
    checked = 0
    for item in m["checks"]:
        exact_fields(item, ("segment_id", "state", "notes"))
        sid = item["segment_id"]
        require(isinstance(sid, str) and sid in ids, "Лишний или повторный segment_id")
        ids.remove(sid)
        require(item["state"] in ("verified", "unverified") and isinstance(item["notes"], str),
                "Неверная запись checks")
        checked += item["state"] == "verified"
    require(not ids, "Пропущены checks")
    state = "verified" if checked == len(m["checks"]) else "partial" if checked else "unverified"
    require(state == "verified" or m["notes"].strip(), "Опишите неполную сверку в notes")
    return m, catalog, state


def export(source, destination, metadata, *, select=None, checks=None):
    exact_fields(metadata, META)
    raw = validate_catalog(read(source))
    segments = [{k: s[k] for k in SEGMENT_FIELDS} for s in raw["segments"]
                if select is None or s["segment_id"] in select]
    if select is not None:
        require(len(segments) == len(set(select)), "Неизвестный сегмент")
    catalog = validate_catalog(dict(schema_version="1.0", source_duration=raw["source_duration"],
                                    assets_are_real=raw["assets_are_real"], segments=segments))
    require(not destination.exists(), f"Папка уже существует {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        root = Path(tmp)
        write(root / "catalog.json", catalog)
        hashes = assets(source.parent, catalog, root)
        if checks is None:
            checks = [dict(segment_id=s["segment_id"], state="unverified",
                           notes="Ожидает ручной сверки речи и границ.") for s in segments]
        write(root / MANIFEST, dict(metadata, schema_version="1.0", catalog_file="catalog.json",
              catalog_sha256=digest(root / "catalog.json"), assets_are_real=catalog["assets_are_real"],
              checks=checks, assets=[dict(file=k, sha256=v) for k, v in hashes.items()]))
        verify(root)
        root.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    build = commands.add_parser("export")
    build.add_argument("catalog", type=Path)
    build.add_argument("destination", type=Path)
    build.add_argument("--source-id", required=True)
    build.add_argument("--title", required=True)
    build.add_argument("--source-url")
    build.add_argument("--usage-note", required=True)
    build.add_argument("--notes", default="Ручная сверка не проводилась.")
    build.add_argument("--segments", nargs="+")
    commands.add_parser("verify").add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "export":
            export(args.catalog, args.destination, {k: getattr(args, k) for k in META}, select=args.segments)
        m, catalog, state = verify(args.destination)
        print(m["source_id"], state, len(catalog["segments"]), "segments,", len(m["assets"]), "frames",
              m["catalog_sha256"])
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
