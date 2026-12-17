"""Основные прогоны: зафиксированный набор, папки запусков, материалы для слепой оценки, сводка.

Папка эксперимента ROOT:
  set/                       копия набора (cases.json, sources/, controls/), сверяется с lock своей версии
  experiment.json            набор, lock, настройки, план заданий; итог остановки и невыполненные задания
  runs/<case>__r<повтор>/    папки запусков main.run: планы, review, run.json, metrics/, report.html
  runs.json, base.json       входы rating_kit.py samples
  manifest.json, packets/    после kit: манифест (у организатора) и пакеты оценщикам
  summary.json, summary.md   после summary

  run      прогнать natural-случаи набора с общими лимитами; повторный вызов с теми же настройками продолжает
           с невыполненных заданий, а при других настройках отказывается
  kit      манифест и пакеты оценщикам (rating_kit.py samples + packets), один раз на эксперимент
  summary  сводка по запускам, с согласованными оценками — и по качеству baseline → verified

  python3 scripts/evaluation_set.py build output/sets/main_v1
  python3 scripts/experiment.py run output/sets/main_v1 --root output/experiments/main_v1 --experiment-id main_v1
  python3 scripts/experiment.py kit output/experiments/main_v1 --raters rater_1 rater_2
  python3 scripts/experiment.py summary output/experiments/main_v1 --ratings output/experiments/main_v1/ratings.json \\
      --adjudications output/experiments/main_v1/adjudications.json

Набор сверяется с lock всегда: docs/evaluation/<dataset_id>/lock.json или папка версии из --set-dir.
Без lock, с другим набором в ROOT/set или с изменёнными файлами прогон не начинается.
"""
import argparse
import json
import re
import shutil
import statistics
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contracts import ContractError, require
from evaluation import (CRITERIA, digest_file, ident, read_json, source_dir, validate_adjudications,
                        validate_case_files, validate_ratings, write_json)
from run_context import Limits, read_metrics, utc_now

PROJECT = Path(__file__).resolve().parents[1]
SET = "set"
CASES_FILE = f"{SET}/cases.json"
RUNS = "runs"
EXPERIMENT = "experiment.json"
DONE = ("accepted", "needs_human_review")
# После таких ошибок следующие запуски упадут так же: квота, недоступная модель, сломанный набор или сервис.
# Серия останавливается, чтобы не тратить запросы и не наполнять выборку системными сбоями.
SYSTEMIC = ("model_unavailable", "internal_error", "invalid_input")
# Совпадение настроек при продолжении серии: иначе в одном эксперименте окажутся разные условия.
SETTINGS = ("mode", "models", "limits", "planner_prompt_sha256", "reviewer_prompt_sha256", "code_revision", "code_dirty")


def save_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_id_for(experiment_id, case_id, repeat):
    run_id = f"{experiment_id}-{case_id}-r{repeat}"
    require(len(run_id) <= 64, f"run_id длиннее 64 символов: {run_id}")
    return ident(run_id, "run_id")


def project_path(path):
    path = Path(path).resolve()
    return path.relative_to(PROJECT).as_posix() if path.is_relative_to(PROJECT) else str(path)


# --- run ----------------------------------------------------------------------------------

def lock_dir(dataset_id, set_dir=None):
    """Папка зафиксированной версии набора: cases.json, expected.json, lock.json."""
    folder = Path(set_dir) if set_dir else PROJECT / "docs/evaluation" / ident(dataset_id, "dataset_id")
    require((folder / "lock.json").is_file(),
            f"Нет lock.json набора {dataset_id} в {project_path(folder)}: прогон идёт только по зафиксированной версии")
    lock = read_json(folder / "lock.json")
    require(lock.get("dataset_id") == dataset_id, f"lock.json в {project_path(folder)} относится к другому набору")
    return folder


def prepare_root(bundle, root, set_dir=None):
    """Копия набора внутри ROOT: rating_kit читает cases.json и источники относительно корня эксперимента.
    Исходная папка и копия сверяются с lock своей версии при любом dataset_id."""
    from scripts.evaluation_set import verify as verify_set
    bundle, root = Path(bundle).resolve(), Path(root).resolve()
    cases = read_json(bundle / "cases.json")
    folder = lock_dir(cases.get("dataset_id"), set_dir)
    verify_set(bundle, folder)
    target = root / SET
    if target.exists():
        require(digest_file(target / "cases.json") == digest_file(bundle / "cases.json"),
                "В ROOT/set другой набор: для нового набора нужна новая папка эксперимента")
    else:
        root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(bundle, target)
    verify_set(target, folder)
    validate_case_files(target, cases)
    return cases, folder


def current_settings(demo, limits):
    """Настройки, с которыми main.run запишет run.json: режим, модели, лимиты, промпты, commit."""
    import main
    revision, dirty = main.code_state()
    return {"mode": "demo" if demo else "live", "models": main.models(demo), "limits": limits.as_dict(),
            **{key: main.digest(path) for key, path in main.PROMPTS.items()},
            "code_revision": revision, "code_dirty": dirty}


def experiment_record(root, record):
    """experiment.json: при первом запуске пишется, при продолжении сверяется. Новая серия — новый ID и папка."""
    path = root / EXPERIMENT
    if not path.is_file():
        require(not (root / "runs.json").exists(), "В ROOT есть runs.json без experiment.json: нужна новая папка")
        save_json(path, {**record, "created_at": utc_now(), "stopped": None, "not_run": []})
        return read_json(path)
    old = read_json(path)
    differ = [k for k in ("experiment_id", "dataset_id", "cases_sha256", "lock_file", "lock_sha256",
                          "repeats_per_case", "case_ids") if old.get(k) != record[k]]
    differ += [f"settings.{k}" for k in SETTINGS if (old.get("settings") or {}).get(k) != record["settings"][k]]
    require(not differ, "Эксперимент в этой папке начат с другими параметрами: " + ", ".join(differ) +
            ". Продолжать можно только с теми же; новая серия — с новым experiment_id в новой папке")
    return old


def run_experiment(bundle, root, experiment_id, *, repeats=1, case_ids=None, demo=False, limits=None,
                   raters=("rater_1", "rater_2"), pause=0.0, notes="", set_dir=None, allow_dirty=False, log=print):
    import main
    ident(experiment_id, "experiment_id")
    require(repeats >= 1, "repeats: минимум 1")
    root = Path(root).resolve()
    limits = limits or Limits()
    settings = current_settings(demo, limits)
    if not demo:
        require(settings["code_revision"], "Не удалось определить commit кода: живая серия без него не прослеживается")
        require(allow_dirty or not settings["code_dirty"],
                "В рабочей копии есть незакоммиченные правки: живую серию запускайте из чистого commit")
    cases, folder = prepare_root(bundle, root, set_dir)
    natural = [c for c in cases["cases"] if c["category"] == "natural" and c["expected_behavior"] == "usable_plan"
               and (not case_ids or c["case_id"] in case_ids)]
    require(natural, "Нет natural-случаев для прогона")
    require(not case_ids or {c["case_id"] for c in natural} == set(case_ids), "--case: только natural case_id набора")
    meta = experiment_record(root, {
        "schema_version": "1.0", "experiment_id": experiment_id, "dataset_id": cases["dataset_id"],
        "cases_sha256": digest_file(root / CASES_FILE), "lock_file": project_path(folder / "lock.json"),
        "lock_sha256": digest_file(folder / "lock.json"), "settings": settings, "repeats_per_case": repeats,
        "case_ids": [c["case_id"] for c in natural], "rater_ids": list(raters)})
    (root / RUNS).mkdir(exist_ok=True)
    previous = read_json(root / "runs.json") if (root / "runs.json").is_file() else []
    listed = {(r["case_id"], r["repeat"]): r for r in previous}
    jobs = [(case, repeat) for repeat in range(1, repeats + 1) for case in natural]
    stopped = None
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
        listed[(case["case_id"], repeat)] = {"case_id": case["case_id"], "repeat": repeat, "run_dir": f"{RUNS}/{name}"}
        save_json(root / "runs.json", sorted(listed.values(), key=lambda r: (r["repeat"], r["case_id"])))
        data = read_json(run_dir / "run.json") if (run_dir / "run.json").is_file() else {}
        error = data.get("error") or {}
        if state != "finished" and error.get("code") in SYSTEMIC:
            stopped = {"case_id": case["case_id"], "repeat": repeat, "run_id": data.get("run_id"),
                       "code": error["code"], "stage": error.get("stage"), "message": error.get("message"),
                       "at": utc_now()}
            log(f"Серия остановлена: {error['code']} — {error.get('message')}. Новых запросов не будет.")
            break
        if state != "finished" and pause and n < len(jobs):
            time.sleep(pause)
    not_run = [{"case_id": c["case_id"], "repeat": r} for c, r in jobs if (c["case_id"], r) not in listed]
    meta.update(stopped=stopped, not_run=not_run)
    save_json(root / EXPERIMENT, meta)
    if not_run:
        log("Не выполнены: " + ", ".join(f"{j['case_id']}/r{j['repeat']}" for j in not_run))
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

HINTS = re.compile(r"\b(baseline|verified|plan_\d+\.json|review_\d+\.json|selection_reason|history\.json)\b", re.I)


def packet_leaks(folder, manifest, root):
    """Подсказки варианта в пакетах: run_id, пути и имена файлов прогона, названия вариантов, пояснения монтажёра."""
    markers = {s["run_id"] for s in manifest["samples"]} | {s["plan_file"] for s in manifest["samples"]}
    for s in manifest["samples"]:
        for scene in read_json(root / s["plan_file"])["scenes"]:
            if len(scene["selection_reason"].strip()) >= 12:
                markers.add(scene["selection_reason"].strip())
    found = []
    for path in sorted(Path(folder).rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        found += [f"{path.relative_to(folder).as_posix()}: {m.group(0)}" for m in HINTS.finditer(text)]
        found += [f"{path.relative_to(folder).as_posix()}: {value[:40]}" for value in markers if value in text]
    return found


def foreign_runs(root, meta):
    """Запуски из runs.json, которые не принадлежат серии: чужая папка или run_id, другие режим, модели, лимиты,
    промпты или commit. Пометки mode=live недостаточно: сценарный или ручной запуск тоже мог её получить."""
    problems = []
    for item in read_json(root / "runs.json"):
        name = f"{item['case_id']}__r{item['repeat']}"
        path = root / item["run_dir"] / "run.json"
        if item["run_dir"] != f"{RUNS}/{name}" or not path.is_file():
            problems.append(f"{name}: не запуск этой серии ({item['run_dir']})")
            continue
        data = read_json(path)
        wrong = [k for k in SETTINGS if data.get(k) != meta["settings"][k]]
        if data.get("run_id") != run_id_for(meta["experiment_id"], item["case_id"], item["repeat"]):
            wrong.insert(0, "run_id")
        if wrong:
            problems.append(f"{name}: не совпадает с experiment.json: {', '.join(wrong)}")
    return problems


def build_kit(root, raters=None):
    """Манифест и пакеты строятся один раз: после выдачи пакетов новые sample_id не генерируются."""
    from scripts.evaluation_set import verify as verify_set
    from scripts.rating_kit import Experiment, build_manifest, build_packets
    root = Path(root).resolve()
    require(not (root / "manifest.json").exists() and not (root / "packets").exists(),
            "manifest.json или packets/ уже есть: пакеты выданы, новые sample_id не создаются")
    meta = read_json(root / EXPERIMENT)
    require(digest_file(PROJECT / meta["lock_file"]) == meta["lock_sha256"], "lock.json набора изменился после прогона")
    verify_set(root / SET, (PROJECT / meta["lock_file"]).parent)
    require(meta["settings"]["mode"] == "live", "Демо-эксперимент не входит в оценку")
    foreign = foreign_runs(root, meta)
    require(not foreign, "В runs.json запуски не из этой серии: " + "; ".join(foreign[:5]))
    base = read_json(root / "base.json")
    if raters:
        base["rater_ids"] = list(raters)
    manifest = build_manifest(root, CASES_FILE, read_json(root / "runs.json"), base)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        packets = build_packets(Experiment(root, manifest), Path(tmp) / "packets")
        leaks = packet_leaks(packets, manifest, root)
        require(not leaks, "В пакетах есть подсказки варианта: " + "; ".join(leaks[:5]))
        write_json(root / "manifest.json", manifest)
        packets.rename(root / "packets")
    return manifest


# --- summary ------------------------------------------------------------------------------

def median(values):
    return round(statistics.median(values), 2) if values else None


def costs(run_dir, stages, usage):
    """Baseline ends at the initial plan check. Verified includes the same prefix."""
    calls = read_metrics(run_dir / "metrics", "chat")
    snapshot = run_dir / "metrics.json"
    totals = read_json(snapshot)["totals"] if snapshot.is_file() else {}
    check = next((s for s in stages if s["stage"] == "plan_check" and s["outcome"] == "success"), None)
    baseline_ms = None
    if check and check.get("offset_ms") is not None:
        baseline_ms = round(check["offset_ms"] + check["duration_ms"], 1)

    def cost(attempts, duration):
        known = [c["total_tokens"] for c in attempts if c.get("total_tokens") is not None]
        complete = usage.get("metrics_complete", True) and usage.get("model_attempts") == len(calls)
        return {"duration_ms": duration, "chat_attempts": len(attempts),
                "retries": sum(c["attempt"] > 1 for c in attempts), "known_total_tokens": sum(known),
                "usage_complete": complete and len(known) == len(attempts)}

    return {"baseline_cost": cost([c for c in calls if c["stage"] == "plan"], baseline_ms),
            "verified_cost": cost(calls, totals.get("execution_ms"))}


def run_rows(root):
    rows = []
    for item in read_json(root / "runs.json"):
        run_dir = root / item["run_dir"]
        data = read_json(run_dir / "run.json") if (run_dir / "run.json").is_file() else {}
        stages = read_metrics(run_dir / "metrics", "stage")
        usage = data.get("usage") or {}
        error = data.get("error") or {}
        rows.append({"case_id": item["case_id"], "repeat": item["repeat"], "run_id": data.get("run_id"),
                     "run_dir": item["run_dir"], "mode": data.get("mode"),
                     "result_status": data.get("result_status") if data.get("state") == "finished" else "not_finished",
                     "error_code": error.get("code"), "error_stage": error.get("stage"),
                     "error_message": error.get("message"), "artifacts": data.get("artifacts"),
                     "duration_seconds": data.get("duration_seconds"), "revisions": data.get("revisions"),
                     "model_attempts": usage.get("model_attempts"), "retries": usage.get("retries"),
                     "total_tokens": usage.get("total_tokens"), "attempts_without_usage": usage.get("attempts_without_usage"),
                     "tokens_complete": usage.get("tokens_complete"), "stages": stages,
                     **costs(run_dir, stages, usage)})
    return rows


def planned_jobs(root):
    """Запланированные задания из experiment.json: случаи × повторы."""
    meta = read_json(root / EXPERIMENT) if (root / EXPERIMENT).is_file() else {}
    return [(c, r) for r in range(1, meta.get("repeats_per_case", 0) + 1) for c in meta.get("case_ids", [])], meta


def share(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "value": round(numerator / denominator, 3) if denominator else None}


def runs_summary(rows, planned=()):
    n = len(rows)
    statuses = Counter(r["result_status"] for r in rows)
    failed = [r for r in rows if r["result_status"] not in DONE and r["result_status"] != "demo_accepted"]
    started = {(r["case_id"], r["repeat"]) for r in rows}
    known = [r for r in rows if r["total_tokens"] is not None]
    unknown_attempts = sum(r["attempts_without_usage"] or 0 for r in rows)
    no_usage_runs = sum(1 for r in rows if r["total_tokens"] is None)
    stage_times = {}
    for r in rows:
        for s in r["stages"]:
            if s.get("outcome") == "success":
                stage_times.setdefault(f"{s['stage']}/{s['iteration']}", []).append(s["duration_ms"] / 1000)
    return {"planned": len(planned) or n, "runs": n, "started": n,
            "finished": sum(1 for r in rows if r["result_status"] != "not_finished"),
            "not_started": [f"{c}/r{r}" for c, r in planned if (c, r) not in started],
            "by_status": dict(sorted(statuses.items())),
            "completed": sum(statuses[s] for s in DONE),
            "accepted": share(statuses["accepted"], n),
            "accepted_share": round(statuses["accepted"] / n, 3) if n else None,
            "failed": [{"case_id": r["case_id"], "repeat": r["repeat"], "run_id": r["run_id"], "code": r["error_code"],
                        "stage": r["error_stage"], "message": r["error_message"]} for r in failed],
            "failed_by_code": dict(Counter(r["error_code"] for r in failed)),
            "model_attempts": sum(r["model_attempts"] or 0 for r in rows),
            "retries": sum(r["retries"] or 0 for r in rows),
            "tokens": {"known_total": sum(r["total_tokens"] for r in known), "attempts_without_usage": unknown_attempts,
                       "runs_without_usage": no_usage_runs,
                       "complete": unknown_attempts == 0 and no_usage_runs == 0},
            "duration_seconds": {"median": median([r["duration_seconds"] for r in rows if r["duration_seconds"] is not None]),
                                 "max": max((r["duration_seconds"] for r in rows if r["duration_seconds"] is not None), default=None)},
            "stage_seconds_median": {k: median(v) for k, v in sorted(stage_times.items())}}


def quality_summary(root, rows, ratings_path, adjudications_path):
    """Качество по согласованным оценкам. Пара без verified — unavailable. Доли успеха учитывают все начатые запуски.
    Средние оценки считаются по доступным образцам, сравнение — только по полным парам."""
    from scripts.rating_kit import Experiment, check_lock, pair_table
    manifest = read_json(root / "manifest.json")
    experiment = Experiment(root, manifest)
    check_lock(ratings_path)
    ratings, adjudications = read_json(ratings_path), read_json(adjudications_path)
    validate_ratings(ratings, manifest, complete=True)
    validate_adjudications(adjudications, ratings, manifest, plan_valid=experiment.plan_valid, complete=True)
    final = {i["sample_id"]: i for i in adjudications["items"]}
    by_sample = {}
    for r in ratings["ratings"]:
        by_sample.setdefault(r["sample_id"], {})[r["rater_id"]] = {**{c: r[c] for c in CRITERIA},
                                                                    "critical_distortion": r["critical_distortion"]}
    runs = {(r["case_id"], r["repeat"]): r for r in rows}
    for s in manifest["samples"]:
        row = runs.get((s["case_id"], s["repeat"]))
        require(row is not None and row["run_id"] == s["run_id"],
                f"{s['sample_id']}: образец не относится к запуску {s['case_id']}/r{s['repeat']} из runs.json")
        require(digest_file(root / s["plan_file"]) == s["plan_sha256"], f"{s['plan_file']}: план изменён после kit")
    require(len(runs) == len(rows), "Повтор случая в runs.json")
    variants = {}
    for variant in ("baseline", "verified"):
        items = [final[s["sample_id"]] for s in manifest["samples"] if s["variant"] == variant]
        variants[variant] = {"samples": len(items), "usable": sum(i["usable"] for i in items),
                             "usable_share": share(sum(i["usable"] for i in items), len(rows)),
                             "rated_share": share(sum(i["usable"] for i in items), len(items)),
                             "critical_distortion": sum(i["critical_distortion"] for i in items),
                             "mean": {c: round(statistics.mean(i[c] for i in items), 2) if items else None for c in CRITERIA}}
    samples = {(s["case_id"], s["repeat"], s["variant"]): s for s in manifest["samples"]}
    table = {(p["case_id"], p["repeat"]): p for p in pair_table(experiment, adjudications)}

    def sample_view(sample):
        if sample is None:
            return None
        item = final[sample["sample_id"]]
        return {"sample_id": sample["sample_id"], "plan_file": sample["plan_file"], "plan_sha256": sample["plan_sha256"],
                "ratings": by_sample.get(sample["sample_id"], {}),
                "final": {**{c: item[c] for c in CRITERIA}, "critical_distortion": item["critical_distortion"],
                          "usable": item["usable"]}, "decision_note": item["decision_note"]}
    pairs = []
    for key, row in sorted(runs.items()):
        pair = table.get(key, {"baseline_usable": None, "verified_usable": None, "comparison": "unavailable"})
        baseline, verified = samples.get((*key, "baseline")), samples.get((*key, "verified"))
        pairs.append({"case_id": key[0], "repeat": key[1], "run_id": row["run_id"], "result_status": row["result_status"],
                      "baseline_cost": row["baseline_cost"], "verified_cost": row["verified_cost"],
                      "baseline_sample": baseline and baseline["sample_id"],
                      "verified_sample": verified and verified["sample_id"],
                      "same_plan": bool(baseline and verified and baseline["plan_sha256"] == verified["plan_sha256"]),
                      "baseline": sample_view(baseline), "verified": sample_view(verified),
                      "baseline_usable": pair["baseline_usable"], "verified_usable": pair["verified_usable"],
                      "comparison": pair["comparison"]})
    complete = [p for p in pairs if p["comparison"] != "unavailable"]
    return {"experiment_id": manifest["experiment_id"], "ratings_sha256": digest_file(ratings_path),
            "adjudications_sha256": digest_file(adjudications_path), "variants": variants,
            "complete_pairs": {"pairs": len(complete),
                               "baseline_usable": share(sum(bool(p["baseline_usable"]) for p in complete), len(complete)),
                               "verified_usable": share(sum(bool(p["verified_usable"]) for p in complete), len(complete)),
                               "same_plan": sum(p["same_plan"] for p in complete)},
            "pairs": dict(Counter(p["comparison"] for p in pairs)), "pair_rows": pairs}


def summarize(root, ratings=None, adjudications=None):
    root = Path(root).resolve()
    rows = run_rows(root)
    require(rows, "runs.json пуст")
    base = read_json(root / "base.json")
    planned, meta = planned_jobs(root)
    summary = {"experiment_id": base["experiment_id"], "dataset_id": meta.get("dataset_id"),
               "cases_sha256": meta.get("cases_sha256"), "models": base["models"], "limits": base["limits"],
               "planner_prompt_sha256": base["planner_prompt_sha256"],
               "reviewer_prompt_sha256": base["reviewer_prompt_sha256"],
               "code_revision": base["code_revision"], "code_dirty": base["code_dirty"],
               "mode": (meta.get("settings") or {}).get("mode"), "stopped": meta.get("stopped"),
               "runs": runs_summary(rows, planned),
               "run_rows": [{k: v for k, v in r.items() if k != "stages"} for r in rows],
               "quality": None,
               "rules": "Доли запусков считаются от всех начатых запусков, упавшие входят в знаменатель. Токены суммируются "
                        "только по попыткам с известным usage; при attempts_without_usage > 0 сумма — нижняя граница. "
                        "Доля пригодных считается от всех начатых запусков, включая сбои. Средние оценки по "
                        "вариантам — по всем доступным образцам, сравнение baseline → verified — по полным парам."}
    if ratings or adjudications:
        require(ratings and adjudications, "Нужны и --ratings, и --adjudications")
        summary["quality"] = quality_summary(root, rows, Path(ratings), Path(adjudications))
    save_json(root / "summary.json", summary)
    (root / "summary.md").write_text(markdown(summary), encoding="utf-8")
    return summary


def fraction(value):
    return f"{value['numerator']} из {value['denominator']}" + (f" ({value['value']})" if value["value"] is not None else "")


def markdown(summary):
    r = summary["runs"]
    tokens = r["tokens"]
    lines = [f"# Сводка эксперимента {summary['experiment_id']}", "",
             f"Набор `{summary.get('dataset_id')}`, SHA-256 cases.json `{summary.get('cases_sha256')}`. "
             f"Режим: {summary.get('mode') or 'нет данных'}.",
             f"Модели: монтажёр `{summary['models']['planner']}`, проверяющий `{summary['models']['reviewer']}`. "
             f"Код: `{summary['code_revision']}`" + (" с локальными правками." if summary["code_dirty"] else "."),
             f"Промпты: монтажёр `{summary.get('planner_prompt_sha256')}`, проверяющий `{summary.get('reviewer_prompt_sha256')}`.",
             f"Лимиты: {json.dumps(summary['limits'], ensure_ascii=False)}.", "",
             "## Запуски", "",
             f"Запланировано {r['planned']}, начато {r['started']}, завершено {r['finished']}, из них циклом "
             f"(accepted или needs_human_review) {r['completed']}, неуспешных {len(r['failed'])}. "
             f"Принято {fraction(r['accepted'])} от начатых запусков. По статусам: "
             + ", ".join(f"{k} {v}" for k, v in r["by_status"].items()) + ".",
             f"Запросов к моделям {r['model_attempts']}, повторов {r['retries']}. Токены: {tokens['known_total']} "
             "по попыткам с известным usage" + ("." if tokens["complete"] else
                                               f" — нижняя граница: у {tokens['attempts_without_usage']} попыток usage "
                                               f"неизвестен, запусков без сводки {tokens['runs_without_usage']}."),
             f"Длительность запуска: медиана {r['duration_seconds']['median']} с, максимум {r['duration_seconds']['max']} с.", ""]
    if summary.get("stopped"):
        s = summary["stopped"]
        lines += [f"Серия остановлена на {s['case_id']} r{s['repeat']} (`{s['run_id']}`): {s['code']}, этап {s['stage']}. "
                  f"{s.get('message') or ''}", ""]
    if r["not_started"]:
        lines += ["Не начаты: " + ", ".join(r["not_started"]) + ".", ""]
    if r["failed"]:
        lines += ["Неуспешные запуски:", ""] + [f"- {f['case_id']} r{f['repeat']} (`{f['run_id']}`): {f['code']}, этап "
                                               f"{f['stage']}" + (f" — {f['message']}" if f.get("message") else "")
                                               for f in r["failed"]] + [""]
    lines += ["| Случай | Повтор | run_id | Статус | Код | Итоговый план | Запросов | Токены | Время, с |",
              "|---|---|---|---|---|---|---|---|---|"]
    for row in summary["run_rows"]:
        tokens_cell = row["total_tokens"] if row["tokens_complete"] else f"≥ {row['total_tokens'] or 0}"
        final_plan = (row.get("artifacts") or {}).get("final_plan") or "—"
        lines.append(f"| {row['case_id']} | {row['repeat']} | `{row['run_id']}` | {row['result_status']} | "
                     f"{row['error_code'] or '—'} | {final_plan} | {row['model_attempts']} | {tokens_cell} | "
                     f"{row['duration_seconds']} |")
    lines += ["", "## Затраты до проверки и за весь цикл", "",
              "Полный цикл включает первоначальный план. Время без очереди и записи итогового отчёта. "
              "Прочерк означает отсутствие замера, ≥ обозначает неполные данные о токенах.", "",
              "| Случай | Повтор | Вариант | Время, мс | Запросы | Повторы | Токены |",
              "|---|---|---|---|---|---|---|"]
    for row in summary["run_rows"]:
        for variant in ("baseline", "verified"):
            cost = row[variant + "_cost"]
            ms = cost["duration_ms"] if cost["duration_ms"] is not None else "—"
            prefix = "" if cost["usage_complete"] else "≥ "
            lines.append(f"| {row['case_id']} | {row['repeat']} | {variant} | {ms} | {cost['chat_attempts']} | "
                         f"{cost['retries']} | {prefix}{cost['known_total_tokens']} |")
    quality = summary["quality"]
    if quality:
        lines += ["", "## Качество по согласованным оценкам", "",
                  f"Оценки: SHA-256 ratings.json `{quality['ratings_sha256']}`, adjudications.json "
                  f"`{quality['adjudications_sha256']}`.", "", "Доли от всех начатых запусков. Средние по оценённым образцам.", ""]
        for variant, v in quality["variants"].items():
            lines.append(f"- {variant}: пригодных {fraction(v['usable_share'])}, критических искажений "
                         f"{v['critical_distortion']}, средние " + ", ".join(f"{c} {v['mean'][c]}" for c in CRITERIA) + ".")
        c = quality["complete_pairs"]
        lines += ["", f"Полные пары (есть и baseline, и verified): {c['pairs']}, из них с одинаковым планом "
                      f"{c['same_plan']}. Пригодных baseline {fraction(c['baseline_usable'])}, verified "
                      f"{fraction(c['verified_usable'])}.",
                  "Пары baseline → verified: " + ", ".join(f"{k} {v}" for k, v in sorted(quality["pairs"].items())) + ".",
                  "", "| Случай | Повтор | run_id | Статус | baseline: образец, план | verified: образец, план | Итог |",
                  "|---|---|---|---|---|---|---|"]
        for p in quality["pair_rows"]:
            cells = []
            for variant in ("baseline", "verified"):
                v = p[variant]
                cells.append("—" if v is None else
                             f"{v['sample_id']}, `{v['plan_file']}` `{v['plan_sha256'][:12]}`, usable {v['final']['usable']}")
            lines.append(f"| {p['case_id']} | {p['repeat']} | `{p['run_id']}` | {p['result_status']} | "
                         f"{cells[0]} | {cells[1]} | {p['comparison']} |")
    else:
        lines += ["", "Оценок пока нет: это техническая сводка без вывода о качестве."]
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
    r.add_argument("--set-dir", type=Path, help="папка версии набора с lock.json; по умолчанию docs/evaluation/<dataset_id>")
    r.add_argument("--allow-dirty", action="store_true", help="разрешить незакоммиченные правки (только для репетиции)")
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
                                  demo=args.demo, raters=args.raters, pause=args.pause, notes=args.notes,
                                  set_dir=args.set_dir, allow_dirty=args.allow_dirty)
            summary = summarize(args.root)["runs"]
            print(f"Готово: начато {summary['started']} из {summary['planned']}, {summary['by_status']}. "
                  f"experiment.json, base.json и runs.json — в {args.root}")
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
