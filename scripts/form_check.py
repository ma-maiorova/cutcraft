"""Проверка API и веток остановки без моделей: настоящий сервис, сценарные ответы вместо OpenRouter.

Используется очередь интеграционного API. RunContext, метрики и отчёт настоящие, подменён HTTP-транспорт клиента
(model_client.request_json). Сценарий выбирается словом в задании, например «… сценарий:таймаут».
Запуски пишутся в output/form_check/ с mode=scripted, модель в run.json и отчёте — form-check/scripted:free.
Такие запуски не выдаются за живые: rating_kit и experiment.py принимают только mode=live.

  python3 scripts/form_check.py [--port 8010] [--access-code КОД]

Сценарии:
  сценарий:принят          план принят с первой проверки                        accepted
  сценарий:доработка       замечание к scene_2, доработка, повторная проверка   accepted
  сценарий:замечание       замечание осталось после доработки                   needs_human_review
  сценарий:без-изменений   монтажёр вернул план без изменений                   needs_human_review
  сценарий:пояснение       на replace_segment изменено только selection_reason  needs_human_review, без повторной проверки
  сценарий:человек         проверяющий сразу передаёт сцену человеку            needs_human_review
  сценарий:ошибка-ответа   проверяющий вернул не JSON                           failed / invalid_model_output
  сценарий:таймаут         модель не ответила вовремя                           failed / model_timeout
  сценарий:повторы         временный 429 на трёх шагах, третий повтор сверх лимита  failed / budget_exceeded
Без слова сценария — «принят».
"""
import argparse
import json
import os
import sys
import threading
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import model_client  # noqa: E402
import service  # noqa: E402
from planner import build_plan  # noqa: E402
from run_context import Limits  # noqa: E402

MODEL_ID = "form-check/scripted:free"
MODEL = {"id": MODEL_ID, "pricing": {"prompt": "0", "completion": "0"},
         "architecture": {"input_modalities": ["text", "image"]}}
USAGE = {"prompt_tokens": 900, "completion_tokens": 300, "total_tokens": 1200}
SCENARIOS = {
    "принят": ["plan", "accept_all"],
    "доработка": ["plan", "revise_2", "revised", "accept_pending"],
    "замечание": ["plan", "revise_2", "revised", "revise_pending"],
    "без-изменений": ["plan", "revise_2", "same"],
    "пояснение": ["plan", "replace_2", "reason_only"],
    "человек": ["plan", "human_3"],
    "ошибка-ответа": ["plan", "broken"],
    "таймаут": ["timeout"],
    "повторы": ["429", "plan", "429", "revise_2", "429"],
}


def envelope(value):
    content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {"model": MODEL_ID, "choices": [{"message": {"content": content}}], "usage": USAGE}


def item(scene_id, decision="accept", issue="", evidence="", change=""):
    return {"scene_id": scene_id, "decision": decision, "issue": issue, "evidence": evidence, "requested_change": change}


class Script:
    """Ответы одного запуска по порядку. Запуск начинается с запроса /models (метаданные кешируются на запуск)."""

    def __init__(self, sources):
        self.sources, self.lock = sources, threading.Lock()
        self.steps, self.plan, self.catalog = [], None, None

    def catalog_for(self, text):
        for source in self.sources.values():
            catalog = json.loads(Path(source["catalog_path"]).read_text(encoding="utf-8"))
            if any(s["transcript"] in text for s in catalog["segments"]):
                return catalog
        raise RuntimeError("form_check: не найден каталог запроса")

    def __call__(self, path, key, timeout, payload=None, *, on_status=None):
        with self.lock:
            if path == "/models":
                self.steps = None
                if on_status is not None:
                    on_status(200)
                return {"data": [MODEL]}
            body = json.loads(payload) if isinstance(payload, (bytes, str)) else payload
            text = json.dumps(body, ensure_ascii=False)
            if self.steps is None:
                name = next((n for n in SCENARIOS if f"сценарий:{n}" in text), "принят")
                self.steps, self.catalog = list(SCENARIOS[name]), self.catalog_for(text)
                self.plan = self.first_plan()
            if not self.steps:
                raise RuntimeError("form_check: сценарий не предусматривает этот запрос")
            step = self.steps.pop(0)
            if on_status is not None:
                on_status(429 if step == "429" else 200)
            return self.answer(step)

    def first_plan(self):
        plan = build_plan("form check", self.catalog, demo=True)
        for scene in plan["scenes"]:
            words = scene["source_quote"].split()
            scene["caption"] = " ".join(words[:8]) + ("…" if len(words) > 8 else "")
            scene["selection_reason"] = "Сценарный ответ проверки API"
        return plan

    def answer(self, step):
        scenes = self.plan["scenes"]
        if step == "timeout":
            raise model_client.ModelError("Не получен ответ OpenRouter в пределах времени", code="model_timeout")
        if step == "429":
            raise model_client._provider_error(  # временный лимит провайдера: клиент повторяет такой ответ
                429, {"error": {"message": "Provider is temporarily rate-limited upstream"}}, {"Retry-After": "1"})
        if step == "broken":
            return envelope("Вот моя оценка: всё отлично!")
        if step in ("plan", "same"):
            return envelope(self.plan)
        if step == "reason_only":  # проверяющий selection_reason не видит: правки для него нет
            revised = json.loads(json.dumps(self.plan))
            revised["scenes"][1]["selection_reason"] = "Другое пояснение к той же сцене"
            return envelope(revised)
        if step == "revised":
            revised = json.loads(json.dumps(self.plan))
            revised["scenes"][1]["caption"] = revised["scenes"][1]["source_quote"][:90]
            return envelope(revised)
        if step == "accept_all":
            return envelope({"schema_version": "1.0", "items": [item(s["scene_id"]) for s in scenes]})
        if step == "revise_2":
            return envelope({"schema_version": "1.0", "items": [
                item(s["scene_id"]) if n != 1 else
                item(s["scene_id"], "revise_caption", "Подпись обрывает мысль спикера", s["source_quote"][:120],
                     "Взять формулировку ближе к речи")
                for n, s in enumerate(scenes)]})
        if step == "replace_2":
            return envelope({"schema_version": "1.0", "items": [
                item(s["scene_id"]) if n != 1 else
                item(s["scene_id"], "replace_segment", "Фрагмент не отвечает на задание", s["source_quote"][:120],
                     "Взять фрагмент, где прямо сказано о цели программы")
                for n, s in enumerate(scenes)]})
        if step == "accept_pending":
            return envelope({"schema_version": "1.0", "items": [item(scenes[1]["scene_id"])]})
        if step == "revise_pending":
            return envelope({"schema_version": "1.0", "items": [
                item(scenes[1]["scene_id"], "revise_caption", "Подпись всё ещё шире сказанного",
                     scenes[1]["source_quote"][:120], "Сократить до одного утверждения из речи")]})
        if step == "human_3":
            return envelope({"schema_version": "1.0", "items": [
                item(s["scene_id"]) if n != 2 else
                item(s["scene_id"], "needs_human_review", "По кадру нельзя понять, кто говорит",
                     s["source_quote"][:120], "Проверить кадр человеком")
                for n, s in enumerate(scenes)]})
        raise ValueError(step)


def scripted(config):
    """Сервис со сценарными ответами. Имя модели — и в настройках клиента, и в окружении: его пишут run.json и отчёт."""
    os.environ["TEXT_MODEL_NAME"] = os.environ["VISION_MODEL_NAME"] = MODEL_ID
    fake = ("form-check", MODEL_ID, 30)
    patches = [patch.object(service, "settings", return_value=fake), patch.object(model_client, "settings", return_value=fake)]
    for p in patches:
        p.start()
    svc = service.Service(config)
    transport = patch.object(model_client, "request_json", Script(svc.sources))
    transport.start()
    return svc, patches + [transport]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--access-code", default="")
    args = parser.parse_args(argv)
    config = service.Config(scripted=True, access_code=args.access_code, runs=ROOT / "output/form_check", limits=Limits())
    svc, patches = scripted(config)
    svc.start()
    server = service.Server(("127.0.0.1", args.port), svc)
    print(f"Проверка API: http://127.0.0.1:{args.port}/api/v1/health  (сценарные ответы, не модели)", flush=True)
    print("Сценарии: " + ", ".join(f"сценарий:{n}" for n in SCENARIOS), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        for p in reversed(patches):
            p.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
