# CutCraft

CutCraft делает короткий ролик из длинного видео. Вы пишете, о чём должен быть ролик. Монтажёр (LLM) выбирает три фрагмента и пишет к ним заголовки, проверяющий (LLM с изображениями) сверяет их с транскриптом и кадрами. Если он находит ошибку, монтажёр исправляет только эту сцену. На выходе — план ролика (`report.html`) и готовое вертикальное видео (`short.mp4`). Через форму в браузере можно выбрать подготовленный источник, запустить цикл и открыть отчёт, в том числе на общем стенде.

## Документация

- [Project proposal](docs/PROJECT_PROPOSAL.md): проблема, MVP, архитектура, что проверено.
- [Порядок показа демо](docs/DEMO_GUIDE.md).
- [Контракты](docs/CONTRACTS.md): папка запуска, `run.json`, метрики и коды ошибок; [API сервиса](docs/API.md), [JSON Schema](schemas/), [архитектурные решения](docs/adr/README.md).
- [Источник данных](data/SOURCE.md) и [контрольные примеры](examples/).
- Результаты проверок: [монтажёр](docs/evidence/planner/README.md), [проверяющий](docs/evidence/reviewer/README.md), [полный цикл на реальном видео](docs/evidence/real_video/README.md).
- [Оценка качества](docs/evaluation/README.md): контрольные случаи критика, [рубрика](docs/evaluation/RUBRIC.md) и человеческая оценка.
- [Инструкции по модулям](blocks/) и [страница истории запуска](docs/RUN_HISTORY_UI.md).

## Комплекты для команды

[Первый пилот и задания](docs/evidence/sources/README.md) можно собрать без Whisper и запросов к моделям. Для открытого стенда используйте источники из `data/sources/` с указанием авторства и условий из manifest. Интервью Штерна оставьте в закрытом контуре.

```bash
python3 scripts/source_bundle.py verify data/sources/open-culture-voices
python3 main.py --demo --catalog data/sources/open-culture-voices/catalog.json
python3 scripts/prepare_pilot.py output/pilot
```

Для своего видео сначала выполните локальную подготовку ниже, затем экспортируйте переносимый комплект. Целевая папка должна быть новой. При необходимости добавьте `--source-url` и `--segments s1 s4 s5` со своими ID.

```bash
python3 scripts/source_bundle.py export data/prepared/new/catalog.json output/new-source --source-id new --title 'Моё интервью' --usage-note 'Собственная запись для внутреннего пилота'
python3 scripts/source_bundle.py verify output/new-source
```

В комплекте 1.0 есть всё для раскадровки. Для MP4 используйте локальный каталог 1.1 с исходником и словами. Экспорт сохраняет его отдельно и не запускает повторное распознавание.

## Форма и стенд

Форма показывает проверенные комплекты из `data/sources/` с авторством и лицензией, принимает задание, ставит запуск в очередь, показывает этап, итоговый статус или причину сбоя и даёт ссылку на отчёт.

```bash
python3 service.py --demo     # фиксированные ответы ролей, ключ не нужен
python3 service.py            # живые модели, ключ из .env
```

Адрес — http://127.0.0.1:8000/. Запуски выполняются по одному и пишутся в `output/service/<run_id>/`. Маршруты, форматы и ошибки — в [API](docs/API.md). Через Docker: `docker compose --profile web up web` (демо) или `docker compose -f compose.yaml -f compose.live.yaml --profile web up web`; в контейнере сервис слушает все интерфейсы, поэтому нужен `CUTCRAFT_ACCESS_CODE`.

Общий стенд собирается как Hugging Face Space ([как собрать и обновить](deploy/huggingface/README.md)): только два открытых источника (Open Culture Voices и Wikimania 2024), интервью Штерна на стенд не попадает. Код доступа выдаётся в чате команды: без него форма показывает только вход, с ним можно запускать и открывать отчёты. Один запуск за раз, очередь до 5, до 20 живых запусков в сутки, MP4 стенд не собирает, запуски хранятся до перезапуска Space.

## Установка

```bash
git clone https://github.com/ma-maiorova/cutcraft.git
cd cutcraft
cp .env.example .env
```

Впишите ключ OpenRouter в `OPENROUTER_API_KEY` в `.env` и положите нужное видео в папку `media/`.

## Запуск через Docker

```bash
docker compose build
docker compose -f compose.yaml -f compose.live.yaml run --rm app
```

То же без Compose:

```bash
docker build -t cutcraft:local .
docker run --rm --env-file .env --user "$(id -u):$(id -g)" -v "$PWD/output:/app/output" -v "$PWD/media:/app/media:ro" cutcraft:local python scripts/demo.py --live
```

Ключ передаётся только при запуске. Другие папки для результатов и видео задаются через `CUTCRAFT_OUTPUT` и `CUTCRAFT_MEDIA`.

Запуск с контрольной ошибкой: код подменяет первый заголовок на заведомо ложный, проверяющий должен это поймать. Все решения моделей остаются реальными.

```bash
docker compose -f compose.yaml -f compose.live.yaml run --rm app python scripts/demo.py --live --controlled-defect
```

## Что на выходе

Каждый запуск создаёт папку `output/<timestamp>/`:

| Файл | Что это |
|---|---|
| `report.html` | план ролика: задание и статус, шаги цикла, решения проверяющего, «было → стало» и итоговая раскадровка |
| `short.mp4` | видео 9:16 по итоговому плану: заголовок сцены сверху, дословные субтитры снизу |
| `plan_*.json`, `review_*.json` | планы и решения проверяющего по контракту: начальный план, первая проверка, доработка, повторная проверка |
| `run.json` | паспорт запуска: модели, лимиты, хеши промптов и каталога, commit, статус, код ошибки, сводка запросов и токенов |
| `metrics/*.jsonl` | каждая попытка запроса к модели, запросы каталога моделей и интервалы этапов |
| `events.json`, `history.json`, `status.json`, `input.json` | журнал шагов и служебные данные, из которых собраны отчёт и видео |

Статусы: `accepted` — план принят; `needs_human_review` — замечания остались после исправления, доработка не изменила сцены, которые видит проверяющий (план тот же или поменялось только пояснение монтажёра), или сцена передана человеку; `failed` — запуск остановлен с кодом ошибки (`budget_exceeded`, `model_unavailable`, `model_timeout`, `invalid_model_output`, `invalid_input`, `internal_error`). Форматы — в [контрактах](docs/CONTRACTS.md#папка-запуска).

## Зачем LLM, две роли и OpenRouter

LLM выбирает фрагменты по смыслу задания и формулирует короткие заголовки; мультимодальный проверяющий сопоставляет текст с транскриптом и кадрами. В отличие от арифметики таймкодов, эта задача требует смысловой интерпретации. Один вызов модели остаётся возможным baseline: преимущество цикла с критиком ещё предстоит измерить сравнительным экспериментом.

В шаблоне обе роли используют `nvidia/nemotron-3.5-super-vl:free` через OpenRouter: эта модель принимает изображения, доступна через выбранный бесплатный маршрут и дала сохранённые успешные прогоны на нашем видео.

## Без Docker

Нужны Python 3.10+, ffmpeg и Pillow. Остальной код использует только стандартную библиотеку.

```bash
python3 scripts/demo.py --live
```

Задание по умолчанию — «Объясни за 30 секунд, почему учёные уверены, что был Большой взрыв», другое задаётся через `--task`.

### Подготовить каталог из своего видео

Для подготовки нужны ffmpeg, ffprobe и отдельные Python-зависимости. Команды проверены на Python 3.12. При первом запуске faster-whisper скачивает веса модели, распознавание затем идёт локально на CPU. Исходнику нужна аудиодорожка с речью, из которой можно выбрать три сцены суммарной длительностью 20–30 секунд.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-ingest.txt
.venv/bin/python scripts/ingest.py media/new.mp4
```

Для `media/new.mp4` команда создаёт `data/prepared/new/` с каталогом 1.1, исходником, транскриптом, JPEG-кадрами и MP4-клипами со звуком. `--out` задаёт другую новую папку. `--language ru` задаёт язык явно. `--transcript` позволяет повторить нарезку из ранее полученного пословного транскрипта того же видео.

```bash
.venv/bin/python main.py --demo --catalog data/prepared/new/catalog.json --out output/local-video
.venv/bin/python scripts/render_short.py --run output/local-video --allow-demo
```

Так можно получить `report.html` и `short.demo.mp4` по фиксированному плану без ключа. Для живого запуска передайте тот же каталог в `scripts/demo.py --live --catalog data/prepared/new/catalog.json --task "Ваше задание"`. Сборка берёт исходник из каталога. Готовые открытые источники, команды и результаты проверок описаны в [прогонах ingest](docs/evidence/ingest/README.md).

## Настройки `.env`

| Переменная | Значение |
|---|---|
| `OPENROUTER_API_KEY` | ключ OpenRouter |
| `TEXT_MODEL_NAME` | модель монтажёра |
| `VISION_MODEL_NAME` | модель проверяющего, должна принимать изображения; кандидаты: `python3 scripts/list_free_vision_models.py` |
| `OPENROUTER_FREE_ONLY` | `true`: клиент пускает только ID с `:free` и нулевой ценой |
| `MODEL_TIMEOUT_SECONDS` | лимит на один запрос, 1–120 с |
| `OPENROUTER_BASE_URL` | `https://openrouter.ai/api/v1` |

`.env` загружается сам, переменные окружения важнее. Ключ в Git не попадает. Каждый запуск идёт с общим бюджетом (`RunContext`): 300 секунд на весь запуск, до 6 попыток запроса к моделям, до 120 секунд на запрос. Временный сбой провайдера клиент повторяет один раз, всего не больше двух повторов на запуск. Дневной и неопределённый 429, таймаут и невалидный ответ останавливают запуск с кодом ошибки и безопасным пояснением. Платного запасного маршрута нет. Обычно полный цикл делает 2–4 запроса к модели.

Сервис дополнительно читает `CUTCRAFT_ACCESS_CODE`, `CUTCRAFT_QUEUE_LIMIT`, `CUTCRAFT_DAILY_LIVE_RUNS`, `CUTCRAFT_SOURCES` и `CUTCRAFT_RUNS` из окружения ([API](docs/API.md#ограничения)).

## Как устроено

```text
scripts/demo.py или service.py (очередь)
  → main.run                                       один RunContext на запуск: срок, лимиты, метрики
      → build_plan(task, catalog)                  монтажёр
      → validate_plan                              код
      → review_plan(task, catalog, plan, frames)   проверяющий, видит кадры
      → revise_plan(...) при замечаниях            монтажёр
      → validate_revision, повторная проверка      код и проверяющий
      → run.json, metrics/, events.json, history.json, status.json, report.html
  → render_short.render                            видео по итоговому плану (только scripts/demo.py)
```

| Модуль | Что делает |
|---|---|
| `planner.py` | создаёт план и исправляет его по замечаниям |
| `reviewer.py` | проверяет сцены по транскрипту и кадрам; аргументов монтажёра не видит |
| `model_client.py` | ходит в OpenRouter: настройки, бесплатные модели, картинки, лимит времени, разбор JSON |
| `contracts.py`, `schemas/` | проверяют форму, ссылки, таймкоды, цитаты и правила доработки |
| `main.py` | порядок шагов, один раунд исправления, статусы, журнал, `run.json` |
| `run_context.py` | бюджет запуска: общий срок, лимиты попыток и повторов, файлы метрик |
| `render.py` | HTML-отчёт с метриками запуска |
| `service.py`, `web/` | форма и API `/api/v1`, очередь запусков, код доступа |
| `scripts/demo.py` | запуск: цикл, затем сборка видео |
| `scripts/experiment.py` | основные прогоны набора, материалы для слепой оценки, сводка |
| `scripts/form_check.py` | форма и все ветки остановки на сценарных ответах, без моделей |
| `scripts/build_stand.py` | сборка стенда для Hugging Face Space из белого списка файлов |
| `scripts/ingest.py` | подготовка локального видео: пословный транскрипт, нарезка, кадры и клипы |
| `scripts/render_short.py` | видео по итоговому плану, моделей не вызывает |

Оркестратор — обычный код: порядок шагов и лимиты известны заранее. Всё работает в одном процессе и одном контейнере, модели вызываются по API ([ADR-0005](docs/adr/0005-single-container.md), [ADR-0006](docs/adr/0006-shorts-in-container.md)). Форма и очередь работают в том же процессе ([ADR-0008](docs/adr/0008-service-and-stand.md)).

Каталог описывает фрагменты одного видео. Каталог по умолчанию содержит 15 фрагментов интервью Бориса Штерна. Для нового видео каталог 1.1 добавляет пословные таймкоды и путь к клипу каждого фрагмента. План содержит три сцены на 20–30 секунд, у каждой заголовок и дословная цитата. Проверяющий выдаёт одно решение на сцену. Подробности в [контрактах](docs/CONTRACTS.md).

## Проверка

```bash
python3 -m unittest discover -s tests -v
python3 main.py --demo
```

Демо проходит цикл на фиксированных ответах без ключа и показывает механику, а не работу моделей. Форму и ветки остановки (доработка, оставшееся замечание, план без изменений, правка одного пояснения, передача человеку, невалидный ответ, таймаут, лимит повторов) проверяет `python3 scripts/form_check.py` на сценарных ответах, такие запуски помечены `mode: "scripted"`. Живые проверки отдельных ролей: `scripts/check_planner_live.py` и `scripts/check_reviewer_live.py`, [результаты монтажёра](docs/evidence/planner/README.md) и [проверяющего](docs/evidence/reviewer/README.md). Перед PR — [skill проверки](.agents/skills/cutcraft-pr-preflight/SKILL.md).

## Команда

| Участник | GitHub | Модуль |
|---|---|---|
| Марина | [cemouse](https://github.com/cemouse) | [монтажёр](blocks/planner/README.md) |
| Артём | [Anelessar](https://github.com/Anelessar) | [данные и видео](blocks/data/README.md) |
| Галим | [GGalim-AG](https://github.com/GGalim-AG) | [проверяющий](blocks/reviewer/README.md) |
| Кирилл | [KirillRatner](https://github.com/KirillRatner) | [оркестрация](blocks/orchestrator/README.md) |

## Ограничения

Автоматическая подготовка зависит от качества распознавания речи и таймкодов. При длинной фразе без паузы скрипт может разделить её между словами. Проверяющий получает стоп-кадры. Обе роли работают на одной модели. Сохранённые прогоны иллюстрируют поведение системы. Проверка оценивает верность источнику.
