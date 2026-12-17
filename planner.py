"""Блок Марины. Общие интерфейсы сохраняем; сюда подключаем модель."""
from copy import deepcopy
from itertools import combinations
import json
from pathlib import Path
from contracts import validate_catalog, validate_plan, validate_review, validate_revision, validate_task, ContractError
from model_client import InvalidModelOutput, chat_json

ROOT = Path(__file__).resolve().parent

def model_plan(task, catalog, plan=None, review=None, *, runtime=None):
    validate_task(task)
    validate_catalog(catalog)
    prompt = (ROOT / "prompts/planner.txt").read_text(encoding="utf-8")
    schema = json.loads((ROOT / "schemas/plan.schema.json").read_text(encoding="utf-8"))
    prompt += "\nВерни ЭКЗЕМПЛЯР данных, а не саму схему. schema_version должна быть строкой \"1.0\". Поля type/properties/$schema в ответ не включать.\nJSON Schema:\n" + json.dumps(schema, ensure_ascii=False)
    payload = {"task": task, "catalog": catalog}
    if plan is not None:
        validate_plan(plan, catalog)
        validate_review(review, plan)
        payload.update({"plan": plan, "review": review})
    result = chat_json(prompt, payload, schema=schema, max_tokens=8000,
                       reasoning={"max_tokens": 3000}, runtime=runtime)
    try:
        if plan is None:
            return validate_plan(result, catalog)
        return validate_revision(plan, result, review, catalog)
    except ContractError as exc:
        raise InvalidModelOutput(f"Монтажёр вернул некорректный план: {exc}") from None



# Фиксированные ответы для известных фрагментов. ID повторяются в разных каталогах.
_DEMO_CAPTIONS = {
    "13,8 миллиарда лет назад был большой взрыв": "Большой взрыв произошёл 13,8 миллиарда лет назад",
    "галактики разбегаются, это прекрасно видно": "Красное смещение показывает, что галактики разбегаются",
    "Вселенная эволюционирует": "Как Вселенная менялась со временем",
    "what would you do for free knowledge": "A superpower for free knowledge",
    "the language barrier is a huge challenge": "Breaking down language barriers",
    "it would be fake detection": "Detecting fakes as AI advances",
    "welcome to Creative Commons Open Culture Voices": "Welcome to Open Culture Voices",
    "better sharing of cultural heritage": "Better ways to share cultural heritage",
    "open up heritage content online": "Experts discuss opening up heritage online",
}


def _demo_caption(quote):
    for fragment, caption in _DEMO_CAPTIONS.items():
        if fragment in quote:
            return caption
    words = quote.split()
    return quote if len(words) <= 8 else " ".join(words[:8]).rstrip(",.;:") + "…"


def build_plan(task, catalog, *, demo=False, runtime=None):
    validate_task(task)
    validate_catalog(catalog)
    if not demo:
        return model_plan(task, catalog, runtime=runtime)
    # Демонстрационная заглушка: фиксированный выбор, НЕ вызов LLM.
    segments = catalog["segments"][:3]
    if not 20 <= sum(s["end"] - s["start"] for s in segments) <= 30:
        segments = next((group for group in combinations(catalog["segments"], 3)
                         if 20 <= sum(s["end"] - s["start"] for s in group) <= 30), ())
        if not segments:
            raise ContractError("Демо не нашло три целых фрагмента на 20–30 секунд")
    return {"schema_version": "1.0", "scenes": [
        {"scene_id": f"scene_{i}", "segment_id": s["segment_id"],
         "source_start": s["start"], "source_end": s["end"],
         "caption": ("Метод доказал эффективность" if i == 2 else _demo_caption(s["transcript"])),
         "source_quote": s["transcript"], "selection_reason": "Фиксированная демонстрационная сцена"}
        for i, s in enumerate(segments, 1)]}


def revise_plan(task, catalog, plan, review, *, demo=False, runtime=None):
    validate_task(task)
    validate_plan(plan, catalog)
    validate_review(review, plan)
    if any(item["decision"] == "needs_human_review" for item in review["items"]):
        raise ContractError("Нужна ручная проверка, а не автоматическая доработка")
    if all(item["decision"] == "accept" for item in review["items"]):
        return deepcopy(plan)  # Не тратить запрос, если всё принято.
    if not demo:
        return model_plan(task, catalog, plan, review, runtime=runtime)
    updated = deepcopy(plan)
    # Только демонстрация передачи замечаний и обновления артефакта.
    by_id = {s["scene_id"]: s for s in updated["scenes"]}
    for item in review["items"]:
        if item["decision"] == "revise_caption":
            by_id[item["scene_id"]]["caption"] = _demo_caption(by_id[item["scene_id"]]["source_quote"])
    return validate_revision(plan, updated, review, catalog)
