# Кирилл — оркестрация, инфраструктура и результат

Ответственный: [KirillRatner](https://github.com/KirillRatner).

## Что менять

`main.py`, `run_context.py`, `render.py`, `service.py`, `web/`, `contracts.py` (согласованно), общий клиент `model_client.py`, `scripts/demo.py`, `scripts/experiment.py`, `scripts/form_check.py`, `scripts/build_stand.py`, `deploy/`, `Dockerfile`, `compose*.yaml`, `.env.example` и инструкции запуска.

## Что уже работает

Часть задач этого блока сделали другие участники, пока шла интеграция:

- общий клиент OpenRouter с загрузкой `.env`, проверкой бесплатности модели, лимитом времени, передачей изображений и политикой повторов (Марина и Галим);
- цепочка `build_plan → проверки кодом → review_plan → revise_plan → validate_revision → review_plan` с одним раундом доработки и статусами `accepted`, `needs_human_review`, `failed`;
- модели в `.env.example`: `nvidia/nemotron-3.5-super-vl:free` для обеих ролей;
- полный цикл на реальном видео и `report.html` с настоящими кадрами (15 октября, [результаты](../../docs/evidence/real_video/README.md)).

## Задачи

- [x] Страница истории запуска: этапы, входы и выходы, решения критика, сравнение до и после ([описание и приёмка](../../docs/RUN_HISTORY_UI.md)).
- [x] Журнал запуска `events.json`: каждый шаг цикла записывается по ходу работы.
- [x] Показывать в `report.html` поле `evidence` из замечаний критика.
- [x] Запуск в одном Docker-контейнере и через Compose ([ADR-0005](../../docs/adr/0005-single-container.md)).
- [x] Скрипт показа `scripts/demo.py` с живым запуском и режимом контрольной ошибки.

### final-2

- [x] `RunContext` по протоколу Марины (`run_context.py`): общий срок, лимиты попыток и повторов, резерв попытки до запроса, записи попыток и интервалы этапов в `metrics/`, сводка в `run.json`. Неизвестные токены не считаются нулём.
- [x] Цикл: проверка входа и комплекта, обе роли, файлы `plan_0`, `review_0`, `plan_1`, `review_1` по мере появления, не больше одной доработки, итоговый статус. Доработка без изменений, видимых проверяющему (план тот же или изменено только `selection_reason`), не проверяется повторно и даёт `needs_human_review`. При ошибке сохраняется история, код ошибки и безопасное пояснение.
- [x] Сервис и форма: источники, создание запуска, очередь, состояние, отчёт на `/api/v1`; единый формат ошибок; код доступа ([API](../../docs/API.md), [ADR-0008](../../docs/adr/0008-service-and-stand.md)).
- [x] Отчёт: настоящие кадры, «было → стало», место сбоя, метрики запуска.
- [x] Форма и ветки остановки на сценарных ответах (`scripts/form_check.py`): принятие, доработка, оставшееся замечание, план без изменений, передача человеку, невалидный ответ, таймаут, лимит повторов. Такие запуски пишутся с `mode: "scripted"` и в оценку не попадают.
- [ ] Пилот на комплекте Open Culture Voices с живыми ролями.
- [ ] Стенд на Hugging Face Space, ссылка в README, проверка участником вне среды разработки.
- [ ] Основные прогоны `cutcraft_v1`, пакеты для слепой оценки, сводка по согласованным оценкам.

## Запуск

Основной способ — Docker:

```bash
docker compose build
docker compose -f compose.yaml -f compose.live.yaml run --rm app
```

Результат — план (`report.html`) и видео (`short.mp4`) в `output/<timestamp>/`. Если модель недоступна, статус `failed` с кодом ошибки.

Без Docker:

```bash
python3 main.py --demo                     # фиксированные ответы, без ключа
python3 -m unittest discover -s tests -v
python3 scripts/demo.py --live             # живой запуск и видео
python3 service.py [--demo]                # форма и API на http://127.0.0.1:8000/
python3 scripts/form_check.py              # форма на сценарных ответах, без моделей
```

Всё работает локально, модели вызываются по API. Стенд — тот же сервис в Docker Space ([как собрать](../../deploy/huggingface/README.md)). VM, база данных, GPU и запуск Claude Code или Codex внутри приложения не нужны.

## Основные прогоны

Набор `cutcraft_v1` сначала собирается и сверяется с lock, затем прогоняются его natural-случаи с общими лимитами. Каждый запуск — отдельная папка с `run.json`, планами, проверками и метриками; повторный вызов продолжает с незавершённых.

```bash
python3 scripts/evaluation_set.py build output/cutcraft_v1
python3 scripts/experiment.py run output/cutcraft_v1 --root output/experiments/<experiment_id> --experiment-id <experiment_id>
python3 scripts/experiment.py kit output/experiments/<experiment_id> --raters rater_1 rater_2
python3 scripts/experiment.py summary output/experiments/<experiment_id> \
    --ratings output/experiments/<experiment_id>/ratings.json \
    --adjudications output/experiments/<experiment_id>/adjudications.json
```

- `run` копирует набор в `ROOT/set/`, пишет запуски в `ROOT/runs/<case_id>__r<повтор>/`, `runs.json` и `base.json` с моделями, лимитами, хешами промптов и commit из фактических `run.json`. Если запуски различаются по настройкам или коду, это попадает в `notes`.
- `kit` собирает `manifest.json` (остаётся у организатора) и `packets/<rater_id>/` для оценщиков без run_id и названий вариантов. Демо-запуски в оценку не попадают.
- `summary` без оценок считает статусы, неуспешные запуски по кодам, попытки, повторы, токены и длительности. С согласованными оценками добавляет доли пригодных планов baseline и verified и итог каждой пары со ссылкой на run_id и sample_id. Упавший запуск остаётся в знаменателе долей запусков, а его пара — `unavailable`.

## Для защиты

Почему оркестратор — код, а не LLM. Как цикл останавливается и что ограничивает бюджет запуска. Что сохраняется в папке запуска. Чем демо отличается от живого запуска. Почему один контейнер и один процесс с очередью, а не сервис на каждую роль.
