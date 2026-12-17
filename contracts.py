"""Общие контракты команды. Меняем совместно; время — секунды."""
import math
import re

class ContractError(ValueError):
    pass

def require(condition, message):
    if not condition:
        raise ContractError(message)

def exact_fields(value, names):
    require(isinstance(value, dict) and set(value) == set(names), "Поля объекта не соответствуют контракту 1.0")

def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

PLAN_VERSION = "1.1"
PLAN_DURATION_LIMITS = {"1.0": (20, 30), PLAN_VERSION: (15, 45)}
MIN_SHORT_SECONDS, MAX_SHORT_SECONDS = PLAN_DURATION_LIMITS[PLAN_VERSION]
SHORT_DURATION_LABEL = f"{MIN_SHORT_SECONDS}–{MAX_SHORT_SECONDS}"


def duration_fits(seconds, version=PLAN_VERSION):
    lower, upper = PLAN_DURATION_LIMITS[version]
    return lower - 1e-9 <= seconds <= upper + 1e-9


CATALOG_VERSIONS = ("1.0", "1.1")
CATALOG_FIELDS = ("schema_version", "source_duration", "assets_are_real", "segments")
SEGMENT_FIELDS = ("segment_id", "start", "end", "transcript", "frame_paths")
CATALOG_OPTIONAL_1_1 = ("language", "video_path", "transcript_path")
SEGMENT_OPTIONAL_1_1 = ("clip_path", "words")
RELATIVE_PATH = re.compile(r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))(?=.*\S)[^:\\\x00-\x1f]+$")


def fields(value, required, optional=()):
    require(isinstance(value, dict) and set(required) <= set(value) <= set(required) | set(optional),
            "Поля объекта не соответствуют контракту")


def relative_path(value, name):
    require(isinstance(value, str) and RELATIVE_PATH.fullmatch(value),
            f"{name}: нужен относительный путь без «..» с разделителем /")


def words_text(words):
    return " ".join("".join(word["word"] for word in words).split())


def words_in_bounds(words, start, end):
    return [word for word in words if start <= word["start"] and word["end"] <= end]


def validate_words(segment):
    words = segment["words"]
    require(isinstance(words, list) and words, "Нужны слова с таймкодами")
    previous_end = segment["start"]
    for word in words:
        fields(word, ("start", "end", "word"))
        start, end = word["start"], word["end"]
        require(number(start) and number(end) and previous_end <= start <= end <= segment["end"],
                "Таймкоды слов должны идти по порядку внутри сегмента")
        require(isinstance(word["word"], str) and word["word"].strip(), "Нужно слово")
        previous_end = end
    require(words[0]["start"] == segment["start"] and previous_end == segment["end"],
            "Границы сегмента должны совпадать с границами первого и последнего слова")
    require(words_text(words) == segment["transcript"], "Слова не совпадают с transcript сегмента")


def validate_catalog(catalog):
    require(isinstance(catalog, dict), "Каталог должен быть объектом")
    version = catalog.get("schema_version")
    require(version in CATALOG_VERSIONS, "Нужна schema_version 1.0 или 1.1")
    extended = version == "1.1"
    require(number(catalog.get("source_duration")) and catalog["source_duration"] > 0, "Неверная длина источника")
    require(isinstance(catalog.get("assets_are_real"), bool), "Укажите assets_are_real")
    fields(catalog, CATALOG_FIELDS, CATALOG_OPTIONAL_1_1 if extended else ())
    if "language" in catalog:
        require(isinstance(catalog["language"], str) and re.fullmatch(r"[a-z]{2,3}", catalog["language"]),
                "language: код языка, например ru")
    for key in ("video_path", "transcript_path"):
        if key in catalog:
            relative_path(catalog[key], key)
    segments = catalog.get("segments")
    minimum = 1 if extended else 3
    require(isinstance(segments, list) and len(segments) >= minimum, f"Нужно минимум {minimum} сегм.")
    ids = set()
    for s in segments:
        require(isinstance(s, dict), "Сегмент должен быть объектом")
        fields(s, SEGMENT_FIELDS, SEGMENT_OPTIONAL_1_1 if extended else ())
        ident = s.get("segment_id")
        require(isinstance(ident, str) and ident and ident not in ids, "Пустой или повторный segment_id")
        ids.add(ident)
        require(number(s.get("start")) and number(s.get("end")), "Таймкоды должны быть числами")
        require(0 <= s["start"] < s["end"] <= catalog["source_duration"], "Сегмент за границами источника")
        require(isinstance(s.get("transcript"), str) and s["transcript"].strip(), "Нужен transcript")
        require(isinstance(s.get("frame_paths"), list) and s["frame_paths"] and all(isinstance(p, str) and p for p in s["frame_paths"]), "Нужны frame_paths")
        if extended:
            for path in s["frame_paths"]:
                relative_path(path, "frame_paths")
        if "clip_path" in s:
            relative_path(s["clip_path"], "clip_path")
        if "words" in s:
            validate_words(s)
    return catalog

def validate_plan(plan, catalog):
    validate_catalog(catalog)
    require(isinstance(plan, dict) and plan.get("schema_version") in tuple(PLAN_DURATION_LIMITS), "Неверная версия плана")
    exact_fields(plan, ("schema_version", "scenes"))
    scenes = plan.get("scenes")
    minimum = 1 if plan["schema_version"] == PLAN_VERSION else 3
    require(isinstance(scenes, list) and minimum <= len(scenes) <= 3,
            f"Число сцен должно быть от {minimum} до 3")
    intervals = []
    lookup = {s["segment_id"]: s for s in catalog["segments"]}
    ids, used, total = set(), set(), 0
    for s in scenes:
        require(isinstance(s, dict), "Сцена должна быть объектом")
        exact_fields(s, ("scene_id", "segment_id", "source_start", "source_end", "caption", "source_quote", "selection_reason"))
        ident = s.get("scene_id")
        require(isinstance(ident, str) and ident and ident not in ids, "Повторный/пустой scene_id")
        ids.add(ident)
        require(isinstance(s.get("segment_id"), str) and s["segment_id"] in lookup, "Выбран несуществующий segment_id")
        require(s["segment_id"] not in used, "Повтор одного сегмента")
        used.add(s["segment_id"])
        source = lookup[s["segment_id"]]
        require(number(s.get("source_start")) and number(s.get("source_end")), "Неверные таймкоды сцены")
        require(source["start"] <= s["source_start"] < s["source_end"] <= source["end"], "Границы сцены вне сегмента")
        if plan["schema_version"] == PLAN_VERSION:
            start, end = s["source_start"], s["source_end"]
            require(all(end <= left or start >= right for left, right in intervals),
                    "Сцены повторяют часть исходного видео")
            intervals.append((start, end))
        for key in ("caption", "source_quote", "selection_reason"):
            require(isinstance(s.get(key), str) and s[key].strip(), f"Нужно поле {key}")
        transcript = source["transcript"]
        if "words" in source:
            words = words_in_bounds(source["words"], s["source_start"], s["source_end"])
            require(words and words[0]["start"] == s["source_start"] and words[-1]["end"] == s["source_end"],
                    "Границы сцены должны совпадать с границами слов")
            transcript = words_text(words)
        require(s["source_quote"] in transcript, "Цитата отсутствует в транскрипте выбранной сцены")
        total += s["source_end"] - s["source_start"]
    version = plan["schema_version"]
    lower, upper = PLAN_DURATION_LIMITS[version]
    require(duration_fits(total, version), f"Общая длительность должна быть {lower}–{upper} секунд")
    return plan

def validate_review(review, plan):
    require(isinstance(review, dict) and review.get("schema_version") == "1.0", "Неверная версия review")
    exact_fields(review, ("schema_version", "items"))
    items = review.get("items")
    require(isinstance(items, list), "Нужен список items")
    expected = {s["scene_id"] for s in plan["scenes"]}
    ids = set()
    for item in items:
        exact_fields(item, ("scene_id", "decision", "issue", "evidence", "requested_change"))
        require(isinstance(item.get("scene_id"), str) and item["scene_id"] in expected and item["scene_id"] not in ids, "Неизвестная или повторная сцена review")
        ids.add(item["scene_id"])
        decision = item.get("decision")
        require(isinstance(decision, str) and decision in ("accept", "revise_caption", "replace_segment", "adjust_bounds", "needs_human_review"), "Неизвестное решение")
        for key in ("issue", "evidence", "requested_change"):
            require(isinstance(item.get(key), str), f"Нужно строковое поле {key}")
            if decision != "accept":
                require(item[key].strip(), f"Для замечания нужно непустое {key}")
    require(ids == expected, "Проверяющий должен оценить каждую сцену")
    return review


def validate_task(task):
    require(isinstance(task, str) and task.strip(), "Нужно непустое текстовое задание")
    require(len(task) <= 4000, "Задание длиннее 4000 символов")
    return task


def validate_revision(before, after, review, catalog):
    validate_plan(before, catalog)
    validate_review(review, before)
    validate_plan(after, catalog)
    require(before["schema_version"] == after["schema_version"], "При исправлении изменена версия плана")
    require(not any(i["decision"] == "needs_human_review" for i in review["items"]), "Нужна ручная проверка, а не автоматическая доработка")
    original = {s["scene_id"]: s for s in before["scenes"]}
    updated = {s["scene_id"]: s for s in after["scenes"]}
    require(list(original) == list(updated), "При исправлении изменены идентификаторы или порядок сцен")
    editable_fields = {
        "accept": set(),
        "revise_caption": {"caption"},
        "adjust_bounds": {"source_start", "source_end", "source_quote"},
        "replace_segment": {"segment_id", "source_start", "source_end", "caption", "source_quote", "selection_reason"},
    }
    for item in review["items"]:
        scene_id = item["scene_id"]
        old, new = original[scene_id], updated[scene_id]
        changed = {field for field in old if old[field] != new[field]}
        require(changed <= editable_fields[item["decision"]],
                "Модель изменила поля вне разрешённой правки")
    return after
