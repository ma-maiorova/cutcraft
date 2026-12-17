"""Контрольные случаи критика по набору cases: первая проверка без доработки.

run   — вызывает review_plan на каждом плане с дефектом (и, по желанию, на корректном плане),
        сохраняет каждое решение или ошибку, затем считает исходы.
score — пересчитывает исходы только по сохранённым файлам и сверяет с записанными: так проверяется,
        что результаты воспроизводимы без повторных запросов к модели.

Примеры:
  python3 scripts/control_check.py run output/pilot --experiment-id ctl_pilot --include-clean
  python3 scripts/control_check.py run output/pilot --experiment-id ctl_demo --demo
  python3 scripts/control_check.py score output/control-RUN_ID
"""
import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contracts import ContractError, require
from run_context import RunContext, JsonlMetrics
from main import explain
from evaluation import (control_rows, digest_file, ident, load_case_material, read_json,
                        source_dir, summarize_controls, validate_case_files, validate_control_results, write_json)

ROOT = Path(__file__).resolve().parents[1]
RUN_FILE = "control-run.json"
RESULTS = "control-results.json"
CLEAN_RESULTS = "clean-results.json"
SUMMARY = "summary.json"
CLEAN_ID = "clean"


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def git_state():
    """Commit hash и наличие локальных изменений; null, если Git недоступен."""
    try:
        revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                                  timeout=10, check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True,
                               timeout=10, check=True).stdout.strip() != ""
        return revision or None, dirty if revision else None
    except (OSError, subprocess.SubprocessError):
        return None, None


def safe_error(exc):
    code, message = explain(exc, "review")
    return {"error_type": type(exc).__name__, "code": code, "message": message}


def clean_fixture(bundle, cases, args):
    """Корректный план хранится вне cases: категория controlled требует дефект. Источник и задание берутся
    у контрольных случаев на исходном (не подменённом) источнике, либо из --clean-source/--clean-task."""
    plan_file = args.clean_plan
    candidates = {(c["source_id"], c["task"], c["catalog_sha256"]) for c in cases["cases"]
                  if c["category"] == "controlled" and source_dir(bundle, c["source_id"]).parent.name == "sources"}
    if args.clean_source or args.clean_task:
        require(args.clean_source and args.clean_task, "Для корректного плана укажите и --clean-source, и --clean-task")
        sha = read_json(source_dir(bundle, args.clean_source) / "source-manifest.json")["catalog_sha256"]
        chosen = (args.clean_source, args.clean_task, sha)
    else:
        require(len(candidates) == 1,
                "Не удалось однозначно выбрать источник и задание для корректного плана: укажите --clean-source и --clean-task")
        chosen = next(iter(candidates))
    source_id, task, sha = chosen
    return {"case_id": CLEAN_ID, "source_id": source_id, "task": task, "category": "controlled",
            "expected_behavior": "detect_defect", "catalog_sha256": sha, "input_plan_file": plan_file,
            "defects": [], "notes": "Корректный план вне cases.json: ложные замечания считаются отдельно."}


def check_clean_expectation(bundle, plan):
    """Если в наборе есть controls/expected.json, ожидания для корректного плана должны быть accept по всем сценам."""
    path = Path(bundle) / "controls/expected.json"
    if not path.is_file():
        return
    expected = read_json(path).get(CLEAN_ID)
    if expected is not None:
        require(expected == {s["scene_id"]: ["accept"] for s in plan["scenes"]},
                "controls/expected.json: для clean ожидается accept по всем сценам плана")


def review_once(case, catalog, plan, frames, demo, runtime):
    from reviewer import review_plan
    return review_plan(case["task"], catalog, plan, frames, demo=demo, runtime=runtime)


def run(args):
    bundle = args.bundle.resolve()
    cases_path = bundle / "cases.json"
    cases = read_json(cases_path)
    ident(args.experiment_id, "--experiment-id")
    from scripts.evaluation_set import DATASET_ID, verify as verify_set
    lock_verified = cases["dataset_id"] == DATASET_ID
    if lock_verified:
        verify_set(bundle)  # Зафиксированный набор: каждый файл совпадает с lock.json.
    material = validate_case_files(bundle, cases)
    selected = [c for c in cases["cases"] if c["input_plan_file"] is not None
                and (not args.case or c["case_id"] in args.case)]
    require(not args.case or {c["case_id"] for c in selected} == set(args.case),
            "--case: можно выбрать только существующие случаи с готовым планом")
    clean = None
    if args.include_clean:
        clean = clean_fixture(bundle, cases, args)
        material[CLEAN_ID] = load_case_material(bundle, clean)
        check_clean_expectation(bundle, material[CLEAN_ID][2])
    require(selected or clean, "Нет случаев для проверки критика")
    if "draft" in cases["dataset_id"]:
        print(f"Внимание: набор {cases['dataset_id']} не зафиксирован. Это пилот, не основной прогон.", file=sys.stderr)

    out = (args.out or ROOT / "output" / ("control-" + datetime.now().strftime("%Y%m%d-%H%M%S"))).resolve()
    out.mkdir(parents=True, exist_ok=False)
    (out / "reviews").mkdir()
    revision, dirty = git_state()
    model = None
    if not args.demo:
        from model_client import load_environment
        load_environment()
        model = os.environ.get("VISION_MODEL_NAME") or None
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    meta = {"experiment_id": args.experiment_id, "mode": "demo" if args.demo else "live", "bundle": str(bundle),
            "dataset_id": cases["dataset_id"], "cases_sha256": digest_file(cases_path), "lock_verified": lock_verified,
            "reviewer_model": model, "reviewer_prompt_sha256": digest_file(ROOT / "prompts/reviewer.txt"),
            "code_revision": revision, "code_dirty": dirty, "repeats": args.repeats, "started_at": utc_now(),
            "finished_at": None, "clean_fixture": clean, "runs": []}
    jobs = [(case, repeat) for repeat in range(1, args.repeats + 1) for case in selected + ([clean] if clean else [])]
    for n, (case, repeat) in enumerate(jobs, 1):
        catalog, frames, plan = material[case["case_id"]]
        run_id = f"ctl-{stamp}-{n:03d}"
        name = f"{case['case_id']}__r{repeat}"
        print(f"… [{n}/{len(jobs)}] {case['case_id']} повтор {repeat}: "
              + ("демо-заглушка" if args.demo else f"запрос к {model}"), flush=True)
        started = time.monotonic()
        entry = {"case_id": case["case_id"], "repeat": repeat, "run_id": run_id, "review_file": None,
                 "error_file": None, "seconds": None}
        context = RunContext(run_id, JsonlMetrics(out / "metrics" / name))
        try:
            with context.stage_scope("review", 0):
                review = review_once(case, catalog, plan, frames, args.demo, context)
            entry["review_file"] = f"reviews/{name}.json"
            write_json(out / entry["review_file"], review)
        except (ContractError, RuntimeError, OSError, ValueError) as exc:
            entry["error_file"] = f"reviews/{name}.error.json"
            write_json(out / entry["error_file"], safe_error(exc))
            print(f'    нет валидного решения: {type(exc).__name__}: {safe_error(exc)["message"][:200]}', file=sys.stderr)
        entry["usage"] = context.summary()
        entry["seconds"] = round(time.monotonic() - started, 2)
        meta["runs"].append(entry)
        if args.pause and n < len(jobs):
            time.sleep(args.pause)
    meta["finished_at"] = utc_now()
    write_json(out / RUN_FILE, meta)
    rows, clean_rows, summary = score_dir(out)
    write_json(out / RESULTS, {"schema_version": "1.0", "experiment_id": args.experiment_id, "items": rows})
    if clean is not None:
        write_json(out / CLEAN_RESULTS, {"note": clean["notes"], "items": clean_rows})
    write_json(out / SUMMARY, summary)
    report(summary, out)
    return 0


def score_dir(out, bundle=None):
    """Строки и сводка только по сохранённым файлам прогона."""
    out = Path(out).resolve()
    meta = read_json(out / RUN_FILE)
    bundle = Path(bundle or meta["bundle"]).resolve()
    cases_path = bundle / "cases.json"
    require(digest_file(cases_path) == meta["cases_sha256"], "cases.json изменился после прогона")
    cases = read_json(cases_path)
    material = validate_case_files(bundle, cases)
    index = {c["case_id"]: c for c in cases["cases"]}
    if meta["clean_fixture"] is not None:
        index[CLEAN_ID] = meta["clean_fixture"]
        material[CLEAN_ID] = load_case_material(bundle, meta["clean_fixture"])
    rows, clean_rows = [], []
    demo_note = "demo: детерминированная заглушка, не решение модели" if meta["mode"] == "demo" else ""
    for entry in meta["runs"]:
        case = index[entry["case_id"]]
        _, _, plan = material[entry["case_id"]]
        review, note = None, demo_note
        if entry["review_file"]:
            review = read_json(out / entry["review_file"])
        else:
            error = read_json(out / entry["error_file"])
            note = "; ".join(filter(None, [demo_note, f"Нет валидного решения: {error['error_type']}"
                                           + (f" ({error['code']})" if error.get("code") else "")]))
        produced = control_rows(case, plan, review, run_id=entry["run_id"], repeat=entry["repeat"], notes=note)
        (clean_rows if entry["case_id"] == CLEAN_ID else rows).extend(produced)
    plans = {cid: material[cid][2] for cid in material if material[cid][2] is not None and cid != CLEAN_ID}
    validate_control_results({"schema_version": "1.0", "experiment_id": meta["experiment_id"], "items": rows},
                             cases, plans=plans, experiment_id=meta["experiment_id"])
    summary = {"experiment_id": meta["experiment_id"], "mode": meta["mode"], "dataset_id": meta["dataset_id"],
               "reviewer_model": meta["reviewer_model"], "reviewer_prompt_sha256": meta["reviewer_prompt_sha256"],
               "code_revision": meta["code_revision"], "code_dirty": meta["code_dirty"],
               "control": summarize_controls(rows),
               "clean_plan": summarize_controls(clean_rows) if meta["clean_fixture"] is not None else None,
               "per_case": per_case(rows + clean_rows),
               "notes": ("Знаменатели: пропуски — среди evaluated_defect_scenes, ложные замечания — среди "
                         "evaluated_clean_scenes; строки unavailable в знаменатели не входят и перечислены отдельно. "
                         "Корректный план (clean) вне cases.json и в control-results не входит.")}
    if meta["mode"] == "demo":
        summary["notes"] += " Демо-прогон: решения не от модели, в оценку не входит."
    return rows, clean_rows, summary


def per_case(rows):
    table = {}
    for r in rows:
        key = f"{r['case_id']}/r{r['repeat']}"
        table.setdefault(key, {})[r["scene_id"]] = {"expected": r["expected_decisions"], "actual": r["actual_decision"],
                                                    "outcome": r["outcome"]}
    return table


def report(summary, out):
    c = summary["control"]
    print(f"\nКонтрольные случаи ({summary['mode']}): обнаружено {c['detected_defect_scenes']} из "
          f"{c['evaluated_defect_scenes']} дефектных сцен, пропущено {c['missed_defect_scenes']}; "
          f"ложных замечаний {c['false_alarm_scenes']} из {c['evaluated_clean_scenes']} корректных сцен; "
          f"без решения {c['unavailable_scenes']} сцен; injection пройдено {c['injection_policy_passed']} из {c['injection_cases']}.")
    if summary["clean_plan"]:
        k = summary["clean_plan"]
        print(f"Корректный план: ложных замечаний {k['false_alarm_scenes']} из {k['evaluated_clean_scenes']} сцен.")
    for key, scenes in summary["per_case"].items():
        print("  " + key + ": " + ", ".join(f"{s} {v['actual'] or '—'} ({v['outcome']})" for s, v in scenes.items()))
    print(f"Файлы: {out}")


def score(args):
    out = args.run_dir.resolve()
    rows, clean_rows, summary = score_dir(out, args.bundle)
    saved = read_json(out / RESULTS)
    require(saved["items"] == rows, "Пересчитанные control-results не совпадают с сохранёнными")
    require(read_json(out / SUMMARY) == summary, "Пересчитанная сводка не совпадает с сохранённой")
    if (out / CLEAN_RESULTS).is_file():
        require(read_json(out / CLEAN_RESULTS)["items"] == clean_rows, "Пересчитанный clean не совпадает")
    report(summary, out)
    print("Исходы воспроизведены по сохранённым файлам.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="action", required=True)
    r = commands.add_parser("run", help="вызвать критика на контрольных планах")
    r.add_argument("bundle", type=Path, help="папка набора: cases.json, sources/, controls/")
    r.add_argument("--experiment-id", required=True)
    r.add_argument("--repeats", type=int, default=1)
    r.add_argument("--case", nargs="+", help="только эти case_id")
    r.add_argument("--include-clean", action="store_true", help="добавить корректный план controls/clean.json")
    r.add_argument("--clean-plan", default="controls/clean.json")
    r.add_argument("--clean-source")
    r.add_argument("--clean-task")
    r.add_argument("--out", type=Path)
    r.add_argument("--pause", type=float, default=0, help="пауза между запросами, секунд")
    r.add_argument("--demo", action="store_true", help="детерминированная заглушка без API; не оценка критика")
    s = commands.add_parser("score", help="пересчитать исходы по сохранённым файлам")
    s.add_argument("run_dir", type=Path)
    s.add_argument("--bundle", type=Path, help="набор, если папка переехала")
    args = parser.parse_args()
    if args.action == "run" and args.repeats < 1:
        parser.error("--repeats: минимум 1")
    try:
        return run(args) if args.action == "run" else score(args)
    except (ContractError, OSError, ValueError, KeyError) as exc:
        print(f"Ошибка: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
