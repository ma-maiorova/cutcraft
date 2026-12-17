"""Основные прогоны final-2: зафиксированный набор, папки запусков, материалы для слепой оценки, сводка.

Папка эксперимента ROOT:
  set/                       копия набора (cases.json, sources/, controls/), сверяется с lock
  runs/<case>__r<повтор>/    папки запусков main.run: планы, review, run.json, metrics/, report.html
  runs.json, base.json       входы rating_kit.py samples
  manifest.json, packets/    после kit: манифест (у организатора) и пакеты оценщикам
  summary.json, summary.md   после summary

  run      прогнать natural-случаи набора с общими лимитами; повторный вызов продолжает с незавершённых
  kit      манифест и пакеты оценщикам (rating_kit.py samples + packets)
  summary  сводка по запускам, с согласованными оценками — и по качеству baseline → verified

  python3 scripts/evaluation_set.py build output/cutcraft_v1
  python3 scripts/experiment.py run output/cutcraft_v1 --root output/experiments/main_v1 --experiment-id main_v1
  python3 scripts/experiment.py kit output/experiments/main_v1 --raters rater_1 rater_2
  python3 scripts/experiment.py summary output/experiments/main_v1 --ratings output/experiments/main_v1/ratings.json \\
      --adjudications output/experiments/main_v1/adjudications.json
"""
import argparse
import json
import shutil
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contracts import ContractError, require
from evaluation import (CRITERIA, digest_file, ident, read_json, source_dir, validate_adjudications,
                        validate_case_files, validate_ratings, write_json)
from run_context import Limits, read_metrics

SET = "set"
CASES_FILE = f"{SET}/cases.json"
RUNS = "runs"
DONE = ("accepted", "needs_human_review")


def save_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_id_for(experiment_id, case_id, repeat):
    run_id = f"{experiment_id}-{case_id}-r{repeat}"
    require(len(run_id) <= 64, f"run_id длиннее 64 символов: {run_id}")
    return ident(run_id, "run_id")


# --- run ----------------------------------------------------------------------------------

def prepare_root(bundle, root):
    """Копия набора внутри ROOT: rating_kit читает cases.json и источники относительно корня эксперимента,
    а сама папка набора должна совпадать с lock без лишних файлов."""
    from scripts.evaluation_set import DATASET_ID, verify as verify_set
    bundle, root = Path(bundle).resolve(), Path(root).resolve()
    cases = read_json(bundle / "cases.json")
    if cases["dataset_id"] == DATASET_ID:
        verify_set(bundle)
    target = root / SET
    if target.exists():
        require(digest_file(target / "cases.json") == digest_file(bundle / "cases.json"),
                "В ROOT/set другой набор: для нового набора нужна новая папка эксперимента")
    else:
        root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(bundle, target)
    if cases["dataset_id"] == DATASET_ID:
        verify_set(target)
    validate_case_files(target, cases)
    return cases


def run_experiment(bundle, root, experiment_id, *, repeats=1, case_ids=None, demo=False, limits=None,
                   raters=("rater_1", "rater_2"), pause=0.0, notes="", log=print):
    import main
    ident(experiment_id, "experiment_id")
    require(repeats >= 1, "repeats: минимум 1")
    root = Path(root).resolve()
    cases = prepare_root(bundle, root)
    limits = limits or Limits()
    natural = [c for c in cases["cases"] if c["category"] == "natural" and (not case_ids or c["case_id"] in case_ids)]
    require(natural, "Нет natural-случаев для прогона")
    require(not case_ids or {c["case_id"] for c in natural} == set(case_ids), "--case: только natural case_id набора")
    (root / RUNS).mkdir(exist_ok=True)
    previous = read_json(root / "runs.json") if (root / "runs.json").is_file() else []
    listed = {(r["case_id"], r["repeat"]): r for r in previous}
    jobs = [(case, repeat) for repeat in range(1, repeats + 1) for case in natural]
    for n, (case, repeat) in enumerate(jobs, 1):
        name = f"{case['case_id']}__r{repeat}"
        run_dir = root / RUNS / name
        state = (read_json(run_dir / "run.json") if (run_dir / "run.json").is_file() else {}).get("state")
        if state == "finished":
            log(f"[{n}/{len(jobs)}] {name}: уже выполнен")
        else:
            if run_dir.exists():  # прерванный запуск не продолжается: начинается заново с новой папкой
                run_dir.rename(run_dir.with_name(f"{name}.aborted-{time.strftime('%Y%m%d-%H%M%S')}"))
            catalog = source_dir(root / SET, case["source_id"]) / "catalog.json"
            log(f"[{n}/{len(jobs)}] {name}: " + ("демо" if demo else "живые модели"))
            try:
                status = main.run(case["task"], catalog, run_dir, demo, limits=limits,
                                  run_id=run_id_for(experiment_id, case["case_id"], repeat), source_id=case["source_id"])
            except Exception as exc:
                status = f"failed ({main.safe_message(exc)})"
            log(f"    {status}")
            if pause and n < len(jobs):
                time.sleep(pause)
        listed[(case["case_id"], repeat)] = {"case_id": case["case_id"], "repeat": repeat, "run_dir": f"{RUNS}/{name}"}
        save_json(root / "runs.json", sorted(listed.values(), key=lambda r: (r["repeat"], r["case_id"])))
    base = experiment_base(root, experiment_id, repeats, raters, notes)
    save_json(root / "base.json", base)
    return base


def experiment_base(root, experiment_id, repeats, raters, notes):
    """Поля манифеста из фактических run.json. Если запуски шли с разными настройками или кодом — это видно в notes."""
    runs = [read_json(root / r["run_dir"] / "run.json") for r in read_json(root / "runs.json")]
    first = runs[0]
    keys = ("models", "limits", "planner_prompt_sha256", "reviewer_prompt_sha256", "code_revision", "code_dirty")
    differ = [k for k in keys if any(r.get(k) != first.get(k) for r in runs)]
    models = first.get("models") or {"planner": "demo", "reviewer": "demo"}
    note = " ".join(filter(None, [notes, f"Запуски различаются по: {', '.join(differ)}." if differ else ""]))
    return {"experiment_id": experiment_id, "models": models, "limits": first["limits"],
            "planner_prompt_sha256": first["planner_prompt_sha256"],
            "reviewer_prompt_sha256": first["reviewer_prompt_sha256"],
            "code_revision": first.get("code_revision"), "code_dirty": first.get("code_dirty"),
            "repeats_per_case": repeats, "rater_ids": list(raters), "notes": note}


# --- kit ----------------------------------------------------------------------------------

def build_kit(root, raters=None):
    from scripts.rating_kit import Experiment, build_manifest, build_packets
    root = Path(root).resolve()
    base = read_json(root / "base.json")
    if raters:
        base["rater_ids"] = list(raters)
    manifest = build_manifest(root, CASES_FILE, read_json(root / "runs.json"), base)
    write_json(root / "manifest.json", manifest)
    build_packets(Experiment(root, manifest), root / "packets")
    return manifest


# --- summary ------------------------------------------------------------------------------

def median(values):
    return round(statistics.median(values), 2) if values else None


def run_rows(root):
    rows = []
    for item in read_json(root / "runs.json"):
        run_dir = root / item["run_dir"]
        data = read_json(run_dir / "run.json") if (run_dir / "run.json").is_file() else {}
        usage = data.get("usage") or {}
        error = data.get("error") or {}
        rows.append({"case_id": item["case_id"], "repeat": item["repeat"], "run_id": data.get("run_id"),
                     "run_dir": item["run_dir"], "mode": data.get("mode"),
                     "result_status": data.get("result_status") if data.get("state") == "finished" else "not_finished",
                     "error_code": error.get("code"), "error_stage": error.get("stage"),
                     "duration_seconds": data.get("duration_seconds"), "revisions": data.get("revisions"),
                     "model_attempts": usage.get("model_attempts"), "retries": usage.get("retries"),
                     "total_tokens": usage.get("total_tokens"), "attempts_without_usage": usage.get("attempts_without_usage"),
                     "tokens_complete": usage.get("tokens_complete"), "stages": read_metrics(run_dir / "metrics", "stage")})
    return rows


def runs_summary(rows):
    n = len(rows)
    statuses = Counter(r["result_status"] for r in rows)
    failed = [r for r in rows if r["result_status"] not in DONE and r["result_status"] != "demo_accepted"]
    known = [r for r in rows if r["total_tokens"] is not None]
    unknown_attempts = sum(r["attempts_without_usage"] or 0 for r in rows)
    stage_times = {}
    for r in rows:
        for s in r["stages"]:
            if s.get("outcome") == "success":
                stage_times.setdefault(f"{s['stage']}/{s['iteration']}", []).append(s["duration_ms"] / 1000)
    return {"runs": n, "by_status": dict(sorted(statuses.items())),
            "completed": sum(statuses[s] for s in DONE),
            "accepted_share": round(statuses["accepted"] / n, 3) if n else None,
            "failed": [{"case_id": r["case_id"], "repeat": r["repeat"], "run_id": r["run_id"], "code": r["error_code"],
                        "stage": r["error_stage"]} for r in failed],
            "failed_by_code": dict(Counter(r["error_code"] for r in failed)),
            "model_attempts": sum(r["model_attempts"] or 0 for r in rows),
            "retries": sum(r["retries"] or 0 for r in rows),
            "tokens": {"known_total": sum(r["total_tokens"] for r in known), "attempts_without_usage": unknown_attempts,
                       "complete": unknown_attempts == 0 and len(known) == n},
            "duration_seconds": {"median": median([r["duration_seconds"] for r in rows if r["duration_seconds"] is not None]),
                                 "max": max((r["duration_seconds"] for r in rows if r["duration_seconds"] is not None), default=None)},
            "stage_seconds_median": {k: median(v) for k, v in sorted(stage_times.items())}}


def quality_summary(root, rows, ratings_path, adjudications_path):
    """Качество по согласованным оценкам. Пара без verified (упавший запуск) — unavailable, в долю не входит."""
    from scripts.rating_kit import Experiment, check_lock, pair_table
    manifest = read_json(root / "manifest.json")
    experiment = Experiment(root, manifest)
    check_lock(ratings_path)
    ratings, adjudications = read_json(ratings_path), read_json(adjudications_path)
    validate_ratings(ratings, manifest, complete=True)
    validate_adjudications(adjudications, ratings, manifest, plan_valid=experiment.plan_valid, complete=True)
    final = {i["sample_id"]: i for i in adjudications["items"]}
    variants = {}
    for variant in ("baseline", "verified"):
        items = [final[s["sample_id"]] for s in manifest["samples"] if s["variant"] == variant]
        variants[variant] = {"samples": len(items), "usable": sum(i["usable"] for i in items),
                             "usable_share": round(sum(i["usable"] for i in items) / len(items), 3) if items else None,
                             "critical_distortion": sum(i["critical_distortion"] for i in items),
                             "mean": {c: round(statistics.mean(i[c] for i in items), 2) if items else None for c in CRITERIA}}
    samples = {(s["case_id"], s["repeat"], s["variant"]): s["sample_id"] for s in manifest["samples"]}
    by_run = {(r["case_id"], r["repeat"]): r for r in rows}
    table = {(p["case_id"], p["repeat"]): p for p in pair_table(experiment, adjudications)}
    pairs = []
    for key, row in sorted(by_run.items()):
        pair = table.get(key, {"baseline_usable": None, "verified_usable": None, "comparison": "unavailable"})
        pairs.append({"case_id": key[0], "repeat": key[1], "run_id": row["run_id"], "result_status": row["result_status"],
                      "baseline_sample": samples.get((*key, "baseline")), "verified_sample": samples.get((*key, "verified")),
                      "baseline_usable": pair["baseline_usable"], "verified_usable": pair["verified_usable"],
                      "comparison": pair["comparison"]})
    return {"experiment_id": manifest["experiment_id"], "ratings_sha256": digest_file(ratings_path),
            "adjudications_sha256": digest_file(adjudications_path), "variants": variants,
            "pairs": dict(Counter(p["comparison"] for p in pairs)), "pair_rows": pairs}


def summarize(root, ratings=None, adjudications=None):
    root = Path(root).resolve()
    rows = run_rows(root)
    require(rows, "runs.json пуст")
    base = read_json(root / "base.json")
    summary = {"experiment_id": base["experiment_id"], "models": base["models"], "limits": base["limits"],
               "code_revision": base["code_revision"], "code_dirty": base["code_dirty"],
               "runs": runs_summary(rows),
               "run_rows": [{k: v for k, v in r.items() if k != "stages"} for r in rows],
               "quality": None,
               "rules": "Доли запусков считаются от всех запусков, упавшие входят в знаменатель. Токены суммируются "
                        "только по попыткам с известным usage; при attempts_without_usage > 0 сумма — нижняя граница. "
                        "Пара без verified (упавший запуск) — unavailable и в долю пригодных не входит."}
    if ratings or adjudications:
        require(ratings and adjudications, "Нужны и --ratings, и --adjudications")
        summary["quality"] = quality_summary(root, rows, Path(ratings), Path(adjudications))
    save_json(root / "summary.json", summary)
    (root / "summary.md").write_text(markdown(summary), encoding="utf-8")
    return summary


def markdown(summary):
    r = summary["runs"]
    lines = [f"# Сводка эксперимента {summary['experiment_id']}", "",
             f"Модели: монтажёр `{summary['models']['planner']}`, проверяющий `{summary['models']['reviewer']}`. "
             f"Код: `{summary['code_revision']}`" + (" с локальными правками." if summary["code_dirty"] else "."),
             f"Лимиты: {json.dumps(summary['limits'], ensure_ascii=False)}.", "",
             "## Запуски", "",
             f"Всего {r['runs']}, завершены циклом {r['completed']}, принято {r['by_status'].get('accepted', 0)} "
             f"(доля от всех запусков {r['accepted_share']}). По статусам: "
             + ", ".join(f"{k} {v}" for k, v in r["by_status"].items()) + ".",
             f"Запросов к моделям {r['model_attempts']}, повторов {r['retries']}. Токены: {r['tokens']['known_total']} "
             f"по попыткам с известным usage" + (f", у {r['tokens']['attempts_without_usage']} попыток usage неизвестен — "
                                                 "сумма неполная." if not r["tokens"]["complete"] else "."),
             f"Длительность запуска: медиана {r['duration_seconds']['median']} с, максимум {r['duration_seconds']['max']} с.", ""]
    if r["failed"]:
        lines += ["Неуспешные запуски:", ""] + [f"- {f['case_id']} r{f['repeat']} (`{f['run_id']}`): {f['code']}, этап {f['stage']}"
                                               for f in r["failed"]] + [""]
    lines += ["| Случай | Повтор | run_id | Статус | Код | Запросов | Токены | Время, с |", "|---|---|---|---|---|---|---|---|"]
    for row in summary["run_rows"]:
        tokens = row["total_tokens"] if row["tokens_complete"] else f"≥ {row['total_tokens']}"
        lines.append(f"| {row['case_id']} | {row['repeat']} | `{row['run_id']}` | {row['result_status']} | "
                     f"{row['error_code'] or '—'} | {row['model_attempts']} | {tokens} | {row['duration_seconds']} |")
    quality = summary["quality"]
    if quality:
        lines += ["", "## Качество по согласованным оценкам", ""]
        for variant, v in quality["variants"].items():
            lines.append(f"- {variant}: пригодных {v['usable']} из {v['samples']} ({v['usable_share']}), критических "
                         f"искажений {v['critical_distortion']}, средние " +
                         ", ".join(f"{c} {v['mean'][c]}" for c in CRITERIA) + ".")
        lines += ["", "Пары baseline → verified: " + ", ".join(f"{k} {v}" for k, v in sorted(quality["pairs"].items())) + ".",
                  "", "| Случай | Повтор | run_id | Статус | baseline | verified | Итог |", "|---|---|---|---|---|---|---|"]
        for p in quality["pair_rows"]:
            lines.append(f"| {p['case_id']} | {p['repeat']} | `{p['run_id']}` | {p['result_status']} | "
                         f"{p['baseline_sample'] or '—'}: {p['baseline_usable']} | {p['verified_sample'] or '—'}: "
                         f"{p['verified_usable']} | {p['comparison']} |")
    else:
        lines += ["", "Оценок пока нет: раздел качества появится после согласования."]
    lines += ["", summary["rules"], ""]
    return "\n".join(lines)


# --- CLI ----------------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="action", required=True)
    r = commands.add_parser("run", help="прогнать natural-случаи набора")
    r.add_argument("bundle", type=Path, help="собранный набор: scripts/evaluation_set.py build")
    r.add_argument("--root", type=Path, required=True, help="папка эксперимента")
    r.add_argument("--experiment-id", required=True)
    r.add_argument("--repeats", type=int, default=1)
    r.add_argument("--case", nargs="+", help="только эти case_id")
    r.add_argument("--raters", nargs="+", default=["rater_1", "rater_2"])
    r.add_argument("--pause", type=float, default=0, help="пауза между запусками, секунд")
    r.add_argument("--notes", default="")
    r.add_argument("--demo", action="store_true", help="механика без API; в оценку не входит")
    k = commands.add_parser("kit", help="манифест и пакеты оценщикам")
    k.add_argument("root", type=Path)
    k.add_argument("--raters", nargs="+")
    s = commands.add_parser("summary", help="сводка по запускам и оценкам")
    s.add_argument("root", type=Path)
    s.add_argument("--ratings", type=Path)
    s.add_argument("--adjudications", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "run":
            base = run_experiment(args.bundle, args.root, args.experiment_id, repeats=args.repeats, case_ids=args.case,
                                  demo=args.demo, raters=args.raters, pause=args.pause, notes=args.notes)
            summary = summarize(args.root)["runs"]
            print(f"Готово: {summary['runs']} запусков, {summary['by_status']}. base.json и runs.json — в {args.root}")
            if base["notes"]:
                print("Внимание: " + base["notes"])
        elif args.action == "kit":
            manifest = build_kit(args.root, args.raters)
            print(f"{len(manifest['samples'])} образцов. Манифест {args.root / 'manifest.json'} остаётся у организатора, "
                  f"оценщикам — только {args.root / 'packets'}/<rater_id>/")
        else:
            summary = summarize(args.root, args.ratings, args.adjudications)
            print((Path(args.root) / "summary.md").read_text(encoding="utf-8"))
        return 0
    except (ContractError, OSError, ValueError, KeyError) as exc:
        print(f"Ошибка: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
