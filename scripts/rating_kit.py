"""Организация человеческой оценки (final-2 §10): образцы со скрытым вариантом, пакеты оценщикам,
сбор независимых оценок, черновик согласования и итоговая проверка.

Все пути — относительно корня эксперимента ROOT. cases.json лежит в ROOT/<cases_file>, источники
набора — рядом с ним (sources/, controls/), прогоны — внутри ROOT.

  samples  — из папок прогонов natural-случаев собрать experiment-manifest со случайными sample_id
  packets  — пакет каждому оценщику: HTML с кадрами и шаблон оценок; вариант и run_id не показываются
  merge    — проверить заполненные оценки оценщиков и объединить; рядом пишется SHA-256 для контроля неизменности
  adjudicate — совпавшие оценки согласовать автоматически, расхождения оставить пустыми для обсуждения
  check    — проверить всё вместе и показать пары baseline → verified для сверки с агрегатором
"""
import argparse
import html
import base64
import secrets
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contracts import ContractError, require, validate_catalog, validate_plan
from evaluation import (CRITERIA, RUBRIC_VERSION, VERSION, digest_file, draft_adjudications, fields,
                        load_case_material, read_json, relative_file, resolve_inside, validate_adjudications,
                        validate_cases, validate_manifest, validate_ratings, write_json)

BASE_FIELDS = ("experiment_id", "models", "limits", "planner_prompt_sha256", "reviewer_prompt_sha256",
               "code_revision", "code_dirty", "repeats_per_case", "rater_ids", "notes")
LIVE_DONE = ("accepted", "needs_human_review")


# --- Образцы ------------------------------------------------------------------------------

def run_state(run_dir):
    """run_id, mode, result_status и задание прогона: из run.json (final-2) или из старых status.json/input.json."""
    if (run_dir / "run.json").is_file():
        run = read_json(run_dir / "run.json")
        return {"run_id": run["run_id"], "mode": run["mode"], "result_status": run["result_status"],
                "task": run["task"], "catalog_sha256": run["catalog_sha256"], "catalog": None}
    status = read_json(run_dir / "status.json") if (run_dir / "status.json").is_file() else {}
    data = read_json(run_dir / "input.json")
    return {"run_id": run_dir.name, "mode": data["mode"], "result_status": status.get("status"),
            "task": data["task"], "catalog_sha256": None, "catalog": data["catalog"]}


def plan_or_none(run_dir, name, catalog):
    path = run_dir / name
    if not path.is_file():
        return None
    try:
        return validate_plan(read_json(path), catalog)
    except (ContractError, ValueError):
        return None


def pair_plans(run_dir, case, catalog, catalog_sha):
    """baseline — plan_0; verified — последний план истории, если workflow завершился (accepted/needs_human_review).
    Упавший запуск даёт только baseline, если plan_0 валиден: итогового плана у него нет."""
    state = run_state(run_dir)
    require(state["mode"] == "live", f"{run_dir.name}: демо не входит в оценку")
    require(state["task"] == case["task"], f"{run_dir.name}: задание прогона не совпадает с case {case['case_id']}")
    if state["catalog_sha256"] is not None:
        require(state["catalog_sha256"] == catalog_sha, f"{run_dir.name}: другой каталог")
    else:
        require(validate_catalog(state["catalog"]) == catalog, f"{run_dir.name}: другой каталог")
    if plan_or_none(run_dir, "plan_0.json", catalog) is None:
        return state, None, None
    if state["result_status"] not in LIVE_DONE:
        return state, "plan_0.json", None
    history = read_json(run_dir / "history.json")
    require(isinstance(history, list) and history, f"{run_dir.name}: пустая history.json")
    name = f"plan_{len(history) - 1}.json"
    verified = plan_or_none(run_dir, name, catalog)
    require(verified is not None and verified == history[-1]["plan"],
            f"{run_dir.name}: {name} не совпадает с последним планом history.json")
    return state, "plan_0.json", name


def build_manifest(root, cases_file, runs, base, *, token=lambda: "s" + secrets.token_hex(6)):
    root = Path(root).resolve()
    fields(base, BASE_FIELDS, "base")
    cases_path = resolve_inside(root, cases_file, "cases_file")
    cases = validate_cases(read_json(cases_path))
    index = {c["case_id"]: c for c in cases["cases"]}
    require(isinstance(runs, list) and runs, "runs: нужен непустой список")
    samples, seen = [], set()
    for i, item in enumerate(runs):
        fields(item, ("case_id", "repeat", "run_dir"), f"runs[{i}]")
        case = index.get(item["case_id"])
        require(case is not None and case["category"] == "natural", f"runs[{i}]: нужен natural case_id из cases")
        key = (item["case_id"], item["repeat"])
        require(key not in seen, f"runs[{i}]: второй прогон для {key}")
        seen.add(key)
        relative_file(item["run_dir"], f"runs[{i}].run_dir")
        run_dir = (root / item["run_dir"]).resolve()
        require(run_dir.is_relative_to(root) and run_dir.is_dir(), f"runs[{i}]: нет папки прогона внутри ROOT")
        catalog = load_case_material(cases_path.parent, case)[0]
        state, baseline, verified = pair_plans(run_dir, case, catalog, case["catalog_sha256"])
        for variant, name in (("baseline", baseline), ("verified", verified)):
            if name is None:
                continue
            plan_file = (run_dir / name).relative_to(root).as_posix()
            samples.append({"sample_id": token(), "case_id": item["case_id"], "variant": variant,
                            "run_id": state["run_id"], "plan_file": plan_file,
                            "plan_sha256": digest_file(run_dir / name), "repeat": item["repeat"]})
    planned = [(c["case_id"], r) for c in cases["cases"] if c["category"] == "natural"
               for r in range(1, base["repeats_per_case"] + 1)]
    not_started = [f"{c}/{r}" for c, r in planned if (c, r) not in seen]
    notes = base["notes"]
    if not_started:
        notes = (notes + " " if notes else "") + "Не начаты: " + ", ".join(not_started) + "."
    secrets.SystemRandom().shuffle(samples)  # Порядок в манифесте не выдаёт вариант.
    manifest = {"schema_version": VERSION, "experiment_id": base["experiment_id"], "dataset_id": cases["dataset_id"],
                "cases_file": cases_file, "cases_sha256": digest_file(cases_path), "rubric_version": RUBRIC_VERSION,
                **{k: base[k] for k in BASE_FIELDS if k not in ("experiment_id", "notes")},
                "samples": samples, "notes": notes}
    return validate_manifest(manifest, cases, root=root)


# --- Контекст эксперимента ----------------------------------------------------------------

class Experiment:
    def __init__(self, root, manifest):
        self.root = Path(root).resolve()
        self.manifest = manifest
        cases_path = resolve_inside(self.root, manifest["cases_file"], "cases_file")
        require(digest_file(cases_path) == manifest["cases_sha256"], "cases.json изменился после сборки манифеста")
        self.cases = read_json(cases_path)
        validate_manifest(manifest, self.cases, root=self.root)
        self.bundle = cases_path.parent
        self.case_index = {c["case_id"]: c for c in self.cases["cases"]}
        self._material = {}

    def material(self, case_id):
        if case_id not in self._material:
            self._material[case_id] = load_case_material(self.bundle, self.case_index[case_id])
        return self._material[case_id]

    def sample(self, sample_id):
        return next(s for s in self.manifest["samples"] if s["sample_id"] == sample_id)

    def plan(self, sample):
        return read_json(resolve_inside(self.root, sample["plan_file"], "plan_file"))

    def plan_valid(self, sample_id):
        sample = self.sample(sample_id)
        catalog = self.material(sample["case_id"])[0]
        try:
            validate_plan(self.plan(sample), catalog)
            return True
        except ContractError:
            return False


# --- Пакеты оценщикам ---------------------------------------------------------------------

RUBRIC_HTML = """
<table class="rubric"><tr><th>Критерий</th><th>0</th><th>1</th><th>2</th></tr>
<tr><td>faithfulness — верность источнику</td><td>ключевые факты или оговорки искажены</td>
<td>локальная неточность, нужна правка</td><td>все подписи поддержаны выбранным фрагментом, ключевые оговорки сохранены</td></tr>
<tr><td>relevance — соответствие заданию</td><td>план не отвечает заданию</td>
<td>отвечает частично либо есть существенный лишний фрагмент</td><td>три сцены вместе выполняют задание</td></tr>
<tr><td>coherence — связность</td><td>сюжет непонятен, референты или фразы оборваны</td>
<td>понятен после редакторской правки</td><td>связный самодостаточный рассказ без существенных обрывов</td></tr></table>
<p><b>critical_distortion = true</b> — изменение факта или оговорки, переворачивающее смысл. Ложь спикера, точно перенесённая
из источника, не ошибка верности: внешнего фактчекинга нет. <b>notes</b> обязательны при любой оценке ниже 2 или
critical_distortion = true: укажите scene_id и цитату. Оценивайте самостоятельно, не обсуждая с другим оценщиком.</p>
"""
CSS = """body{font:15px/1.45 system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#1d1d1f}
h1{font-size:22px}h2{font-size:18px;margin-top:40px;border-top:2px solid #ccc;padding-top:16px}
.task{background:#f3f3f5;padding:10px 12px;border-radius:6px}.scenes{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.scene{border:1px solid #ddd;border-radius:6px;padding:10px}.scene img{width:100%;height:auto;border-radius:4px;margin-bottom:6px}
.caption{font-weight:600;font-size:16px}.quote{font-style:italic}.meta{color:#666;font-size:13px}
.rubric{border-collapse:collapse;font-size:13px}.rubric td,.rubric th{border:1px solid #ccc;padding:4px 6px;vertical-align:top}
details{margin-top:8px}li{margin:4px 0}"""


def data_url(path):
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}[path.suffix.lower()]
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def sample_html(experiment, sample):
    esc = html.escape
    case = experiment.case_index[sample["case_id"]]
    catalog, frames, _ = experiment.material(sample["case_id"])
    plan = experiment.plan(sample)
    segments = {s["segment_id"]: s for s in catalog["segments"]}
    cards = []
    for scene in plan["scenes"]:
        segment = segments[scene["segment_id"]]
        images = "".join(f'<img alt="кадр {esc(scene["scene_id"])}" src="{data_url(frames[name])}">'
                         for name in segment["frame_paths"])
        cards.append(
            f'<div class="scene">{images}<div class="meta">{esc(scene["scene_id"])} · фрагмент '
            f'{esc(scene["segment_id"])} · {scene["source_start"]:.2f}–{scene["source_end"]:.2f} с '
            f'({scene["source_end"] - scene["source_start"]:.1f} с)</div>'
            f'<div class="caption">{esc(scene["caption"])}</div>'
            f'<div class="quote">«{esc(scene["source_quote"])}»</div>'
            f'<details><summary>Текст фрагмента целиком</summary>{esc(segment["transcript"])}</details></div>')
    source = "".join(f"<li><b>{esc(s['segment_id'])}</b> {s['start']:.2f}–{s['end']:.2f} с: {esc(s['transcript'])}</li>"
                     for s in catalog["segments"])
    return (f'<h2 id="{esc(sample["sample_id"])}">Образец {esc(sample["sample_id"])}</h2>'
            f'<div class="task"><b>Задание:</b> {esc(case["task"])}</div>'
            f'<p class="meta">Порядок сцен — порядок монтажа. Подпись — заголовок на экране, цитата — дословная речь.</p>'
            f'<div class="scenes">{"".join(cards)}</div>'
            f'<details><summary>Все фрагменты источника</summary><ol>{source}</ol></details>')


def build_packets(experiment, out):
    """По одному пакету на оценщика: index.html и ratings.json с пустыми оценками, порядок образцов случайный."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    rng = secrets.SystemRandom()
    for rater in experiment.manifest["rater_ids"]:
        samples = list(experiment.manifest["samples"])
        rng.shuffle(samples)
        folder = out / rater
        folder.mkdir()
        body = "".join(sample_html(experiment, s) for s in samples)
        page = (f'<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><title>CutCraft — оценка, {html.escape(rater)}</title>'
                f'<style>{CSS}</style></head><body><h1>Оценка планов CutCraft — {html.escape(rater)}</h1>'
                f'<p>Образцов: {len(samples)}. Заполните ratings.json: по каждому sample_id три оценки 0–2, '
                f'critical_distortion и notes.</p>{RUBRIC_HTML}{body}</body></html>')
        (folder / "index.html").write_text(page, encoding="utf-8")
        template = {"schema_version": VERSION, "experiment_id": experiment.manifest["experiment_id"], "ratings": [
            {"sample_id": s["sample_id"], "rater_id": rater, **{c: None for c in CRITERIA},
             "critical_distortion": None, "notes": ""} for s in samples]}
        write_json(folder / "ratings.json", template)
    return out


# --- Оценки и согласование ----------------------------------------------------------------

def merge_ratings(manifest, files):
    merged = []
    for path in files:
        doc = read_json(path)
        validate_ratings(doc, manifest)
        raters = {r["rater_id"] for r in doc["ratings"]}
        require(len(raters) == 1, f"{path}: в файле оценщика должны быть оценки одного rater_id")
        merged.extend(doc["ratings"])
    result = {"schema_version": VERSION, "experiment_id": manifest["experiment_id"], "ratings": merged}
    return validate_ratings(result, manifest, complete=True)


def lock_path(ratings_path):
    return Path(str(ratings_path) + ".sha256")


def check_lock(ratings_path):
    lock = lock_path(ratings_path)
    require(lock.is_file(), f"Нет {lock.name}: исходные оценки нужно объединять через merge")
    require(lock.read_text(encoding="utf-8").split()[0] == digest_file(ratings_path),
            "Исходные оценки изменены после объединения: их нельзя исправлять, разногласия решаются в adjudications")


def adjudication_draft(experiment, ratings):
    draft, conflicts = draft_adjudications(ratings, experiment.manifest, plan_valid=experiment.plan_valid)
    for conflict in conflicts:
        draft["items"].append({"sample_id": conflict["sample_id"], "rater_ids": list(experiment.manifest["rater_ids"]),
                               **{c: None for c in CRITERIA}, "critical_distortion": None, "usable": None,
                               "decision_note": ""})
    return draft, conflicts


def conflicts_markdown(experiment, conflicts):
    lines = ["# Расхождения оценщиков", "",
             "Заполните итоговые оценки и мотивированное decision_note в черновике. usable вычисляется: true только "
             "при трёх оценках 2, без critical_distortion и при валидном плане. Исходные ratings не меняются.", ""]
    for conflict in conflicts:
        lines.append(f"## {conflict['sample_id']}")
        for r in conflict["ratings"]:
            scores = ", ".join(f"{c} {r[c]}" for c in CRITERIA)
            lines.append(f"- {r['rater_id']}: {scores}, critical {str(r['critical_distortion']).lower()}"
                         + (f" — {r['notes']}" if r["notes"] else ""))
        lines.append("")
    return "\n".join(lines)


def pair_table(experiment, adjudications):
    """Пары baseline → verified по согласованным оценкам — для сверки с агрегатором, не вместо него."""
    usable = {i["sample_id"]: i["usable"] for i in adjudications["items"]}
    pairs = {}
    for s in experiment.manifest["samples"]:
        pairs.setdefault((s["case_id"], s["repeat"]), {})[s["variant"]] = usable.get(s["sample_id"])
    rows = []
    for (case_id, repeat), p in sorted(pairs.items()):
        b, v = p.get("baseline"), p.get("verified")
        comparison = ("unavailable" if b is None or v is None else
                      {(False, True): "improved", (True, False): "worsened",
                       (True, True): "same_usable", (False, False): "same_unusable"}[(b, v)])
        rows.append({"case_id": case_id, "repeat": repeat, "baseline_usable": b, "verified_usable": v,
                     "comparison": comparison})
    return rows


# --- CLI ----------------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="action", required=True)
    p = commands.add_parser("samples")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--cases", required=True, help="путь cases.json относительно ROOT")
    p.add_argument("--runs", type=Path, required=True, help='JSON: [{"case_id", "repeat", "run_dir"}], run_dir относительно ROOT')
    p.add_argument("--base", type=Path, required=True, help="JSON с полями манифеста от прогона: " + ", ".join(BASE_FIELDS))
    p.add_argument("--out", type=Path, required=True)
    for name in ("packets", "adjudicate", "check", "merge"):
        c = commands.add_parser(name)
        c.add_argument("--root", type=Path, required=True)
        c.add_argument("--manifest", type=Path, required=True)
        if name == "packets":
            c.add_argument("--out", type=Path, required=True)
        if name == "merge":
            c.add_argument("--out", type=Path, required=True)
            c.add_argument("files", type=Path, nargs="+")
        if name in ("adjudicate", "check"):
            c.add_argument("--ratings", type=Path, required=True)
        if name == "adjudicate":
            c.add_argument("--out", type=Path, required=True)
        if name == "check":
            c.add_argument("--adjudications", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "samples":
            manifest = build_manifest(args.root, args.cases, read_json(args.runs), read_json(args.base))
            write_json(args.out, manifest)
            print(f"{len(manifest['samples'])} образцов → {args.out}. Манифест — у организатора, оценщикам не передавать.")
            return 0
        experiment = Experiment(args.root, read_json(args.manifest))
        if args.action == "packets":
            out = build_packets(experiment, args.out)
            print(f"Пакеты: {out}/<rater_id>/index.html и ratings.json")
        elif args.action == "merge":
            ratings = merge_ratings(experiment.manifest, args.files)
            write_json(args.out, ratings)
            lock_path(args.out).write_text(f"{digest_file(args.out)}  {args.out.name}\n", encoding="utf-8")
            print(f"{len(ratings['ratings'])} оценок → {args.out}")
        elif args.action == "adjudicate":
            check_lock(args.ratings)
            draft, conflicts = adjudication_draft(experiment, read_json(args.ratings))
            write_json(args.out, draft)
            md = args.out.with_suffix(".conflicts.md")
            md.write_text(conflicts_markdown(experiment, conflicts), encoding="utf-8")
            print(f"Согласовано автоматически: {len(draft['items']) - len(conflicts)}; к обсуждению: {len(conflicts)} ({md})")
        else:
            check_lock(args.ratings)
            ratings = read_json(args.ratings)
            validate_ratings(ratings, experiment.manifest, complete=True)
            adjudications = read_json(args.adjudications)
            validate_adjudications(adjudications, ratings, experiment.manifest,
                                   plan_valid=experiment.plan_valid, complete=True)
            rows = pair_table(experiment, adjudications)
            usable = sum(i["usable"] for i in adjudications["items"])
            print(f"Всё согласовано: {len(adjudications['items'])} образцов, пригодных {usable}.")
            for r in rows:
                print(f"  {r['case_id']}/r{r['repeat']}: baseline {r['baseline_usable']} → verified "
                      f"{r['verified_usable']} ({r['comparison']})")
        return 0
    except (ContractError, OSError, ValueError, KeyError, StopIteration) as exc:
        print(f"Ошибка: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
