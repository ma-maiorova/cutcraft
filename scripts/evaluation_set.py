"""Зафиксированный набор оценки (final-2 §10): сборка из материалов Артёма и сверка по хешам.

Материалы (источники, подменённые копии, контрольные планы) строит scripts/prepare_pilot.py, он детерминирован.
Зафиксированные cases.json и controls/expected.json хранятся в docs/evaluation/<dataset_id>/, вместе с lock.json —
SHA-256 каждого файла набора. Набор, полученный другим участником или из архива, сверяется с тем же lock.

  build DIR   собрать набор в новую папку и сверить с lock
  verify DIR  сверить готовую папку (например, распакованный архив) с lock
  lock DIR    записать lock.json по собранной папке — только организатору при фиксации новой версии
"""
import argparse
from pathlib import Path
import shutil
import sys
import tempfile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contracts import ContractError, require
from evaluation import digest_file, expected_by_scene, read_json, validate_case_files, write_json

ROOT = Path(__file__).resolve().parents[1]
DATASET_ID = "cutcraft_v1"
SET_DIR = ROOT / "docs/evaluation" / DATASET_ID
FIXED = {"cases.json": "cases.json", "controls/expected.json": "expected.json"}  # путь в наборе -> файл в SET_DIR
NOT_LOCKED = {"README.md"}  # копия документации Артёма, не данные эксперимента
CLEAN = "clean"


def file_hashes(root):
    root = Path(root)
    return {p.relative_to(root).as_posix(): digest_file(p) for p in sorted(root.rglob("*"))
            if p.is_file() and p.relative_to(root).as_posix() not in NOT_LOCKED}


def expected_decisions(root, cases):
    """controls/expected.json по зафиксированным cases: все сцены каждого контрольного плана и корректный план."""
    material = validate_case_files(root, cases)
    expected = {c["case_id"]: expected_by_scene(c, material[c["case_id"]][2])
                for c in cases["cases"] if c["input_plan_file"] is not None}
    clean = read_json(Path(root) / "controls" / f"{CLEAN}.json")
    expected[CLEAN] = {s["scene_id"]: ["accept"] for s in clean["scenes"]}
    return expected


def verify(root, set_dir=SET_DIR):
    """Набор совпадает с lock по каждому файлу, cases проходит все проверки, ожидания согласованы с cases."""
    root = Path(root)
    lock = read_json(set_dir / "lock.json")
    actual = file_hashes(root)
    missing = sorted(set(lock["files"]) - set(actual))
    extra = sorted(set(actual) - set(lock["files"]))
    changed = sorted(k for k in set(lock["files"]) & set(actual) if lock["files"][k] != actual[k])
    require(not missing, f"Нет файлов набора: {', '.join(missing[:5])}")
    require(not extra, f"Лишние файлы в наборе: {', '.join(extra[:5])}")
    require(not changed, f"Файлы отличаются от зафиксированных: {', '.join(changed[:5])}")
    cases = read_json(root / "cases.json")
    require(cases["dataset_id"] == lock["dataset_id"], "dataset_id не совпадает с lock")
    require(read_json(root / "controls/expected.json") == expected_decisions(root, cases),
            "controls/expected.json не соответствует cases.json")
    return cases


def build(dest, set_dir=SET_DIR):
    """Материалы Артёма + зафиксированные cases и ожидания; папка появляется только после успешной сверки."""
    from scripts.prepare_pilot import prepare
    dest = Path(dest)
    require(not dest.exists(), f"Папка уже существует: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        root = Path(tmp) / "set"
        root.mkdir()
        prepare(root)
        for in_set, fixed in FIXED.items():
            (root / in_set).unlink()
            shutil.copyfile(set_dir / fixed, root / in_set)
        cases = verify(root, set_dir)
        root.rename(dest)
    return cases


def write_lock(root, set_dir=SET_DIR):
    root = Path(root)
    cases = read_json(root / "cases.json")
    require(read_json(root / "controls/expected.json") == expected_decisions(root, cases),
            "controls/expected.json не соответствует cases.json")
    write_json(set_dir / "lock.json", {"dataset_id": cases["dataset_id"], "files": file_hashes(root)})


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("build", "verify", "lock"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "build":
            cases = build(args.directory)
        elif args.action == "verify":
            cases = verify(args.directory)
        else:
            write_lock(args.directory)
            print(f"lock.json записан в {SET_DIR}")
            return 0
        lock = read_json(SET_DIR / "lock.json")
        print(f"{cases['dataset_id']}: {len(cases['cases'])} случаев, {len(lock['files'])} файлов совпадают с lock. "
              f"SHA-256 cases.json: {digest_file(Path(args.directory) / 'cases.json')}")
        return 0
    except (ContractError, OSError, ValueError, KeyError) as exc:
        print(f"Ошибка: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
