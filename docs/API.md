# API сервиса `/api/v1`

Сервис — `service.py`: форма, API и очередь запусков в одном процессе ([ADR-0008](adr/0008-service-and-stand.md)). Запуски выполняются по одному в фоновом потоке через `main.run`. Состояние запуска берётся из `run.json` его папки, отчёт — из `report.html` ([папка запуска](CONTRACTS.md#папка-запуска)). Страница и API модели не вызывают: их вызывает только очередь.

```bash
python3 service.py --demo     # фиксированные ответы ролей, ключ не нужен
python3 service.py            # живые модели, ключ и модели из .env
```

Адрес по умолчанию — `http://127.0.0.1:8000/`. Без `CUTCRAFT_ACCESS_CODE` сервис слушает только localhost, иначе отказывается стартовать.

## Доступ

Если задан `CUTCRAFT_ACCESS_CODE`, все маршруты, кроме формы, статики и `health`, требуют код доступа. Код нужен и для запуска, и для чтения отчётов. Передать его можно двумя способами:

- форма: `POST /api/v1/session` с `{"access_code": "..."}`, в ответ — cookie `cutcraft_session` (HttpOnly, SameSite=Lax, 30 дней, Secure за HTTPS). В cookie лежит HMAC от кода, а не сам код. Смена кода закрывает все сессии;
- скрипт: заголовок `X-Access-Code: ...` в каждом запросе.

Неверный код — `401 unauthorized` с задержкой 0,5 с. `DELETE /api/v1/session` удаляет cookie.

## Маршруты

| Метод и путь | Ответ |
|---|---|
| `GET /` , `/app.js`, `/app.css` | форма |
| `GET /api/v1/health` | `200` `{status, mode, ready, problem, auth_required, queue, queue_limit, workers, daily_live_runs, live_runs_today, limits}` |
| `POST /api/v1/session` | `204` и cookie |
| `DELETE /api/v1/session` | `204` |
| `GET /api/v1/sources` | `200` `{"sources": [источник]}` |
| `POST /api/v1/runs` | `202` `{"run": запуск}`, заголовок `Location` |
| `GET /api/v1/runs` | `200` `{"runs": [запуск]}`, последние 20, новые сверху |
| `GET /api/v1/runs/{run_id}` | `200` `{"run": запуск}` |
| `GET /api/v1/runs/{run_id}/report` | `200` `report.html` |

`queue` — сколько запусков ждёт, `queue_limit` — сколько может ждать, `workers` — сколько выполняется одновременно (1). `live_runs_today` — живые запуски с начала суток UTC по `request.json`, `daily_live_runs` — их лимит. По этим полям лимиты стенда проверяются без запусков.

`health.ready=false` и текст в `problem` означают, что запуски сейчас невозможны: например, в живом режиме не задан ключ или нет проверенных комплектов. Режим `mode` — `demo`, `live` или `scripted` (проверка формы на сценарных ответах, см. ниже).

### Источник

Только комплекты из `CUTCRAFT_SOURCES` (по умолчанию `data/sources/`), прошедшие `scripts.source_bundle.verify`. Наружу отдаются авторство, лицензия и ограничения из manifest, без локальных путей и самого manifest:

```json
{"source_id": "open-culture-voices", "title": "Open Culture Voices — Introduction",
 "source_url": "https://...", "usage_note": "Creative Commons, CC BY 3.0 ...", "notes": "Английская речь, ...",
 "verification": "unverified", "segments": 9, "duration_seconds": 133.166, "example_task": "Make a short ..."}
```

### Создание запуска

```json
{"source_id": "open-culture-voices", "task": "Make a short explaining ..."}
```

Других полей быть не должно. Задание проверяет `contracts.validate_task`. Тело — JSON до 16 КБ с `Content-Type: application/json`. Запуск сразу получает папку с `request.json` и `run.json` в состоянии `queued` и встаёт в очередь.

### Запуск

```json
{"run_id": "20261217-032227-01ffce", "state": "finished", "queue_position": null,
 "mode": "live", "source_id": "open-culture-voices", "task": "...",
 "created_at": "...", "started_at": "...", "finished_at": "...", "duration_seconds": 84.1,
 "stage": null, "iteration": null,
 "result_status": "failed",
 "error": {"code": "model_timeout", "stage": "review", "message": "Не получен ответ OpenRouter в пределах времени"},
 "revisions": 0, "report_url": "/api/v1/runs/20261217-032227-01ffce/report",
 "usage": {"model_attempts": 2, "retries": 0, "total_tokens": 4100, "tokens_complete": false, "...": "..."}}
```

- `state`: `queued` → `running` → `finished`. Пока запуск ждёт, `queue_position` — его место в очереди (1 — следующий). Пока выполняется, `stage` и `iteration` — текущий этап.
- `result_status` после завершения: `accepted`, `needs_human_review`, `failed`, в демо — `demo_accepted`.
- `error` — только у `failed`: код из [таблицы кодов](CONTRACTS.md#статусы-и-коды-ошибок), этап и безопасное пояснение без ключа, заголовков и путей.
- `usage` — сводка метрик из `run.json` ([метрики](CONTRACTS.md#метрики-запуска)). Неизвестный объём токенов не считается нулём.
- `report_url` появляется, когда готов `report.html`. У упавшего запуска это частичный отчёт с местом сбоя.

Отчёт отдаётся с `Content-Security-Policy: default-src 'none'; img-src data:; style-src 'unsafe-inline'`: внешних запросов и скриптов в нём нет, кадры встроены в HTML.

## Ошибки

Все ошибки — один формат:

```json
{"error": {"code": "queue_full", "message": "Очередь заполнена, попробуйте через минуту"}}
```

| HTTP | `code` | Когда |
|---|---|---|
| 400 | `invalid_request` | не JSON, лишние поля, пустое задание или длиннее 4000 символов |
| 401 | `unauthorized` | нет или неверный код доступа |
| 404 | `not_found`, `source_not_found`, `run_not_found`, `report_not_ready` | нет такого адреса, источника, запуска или отчёта |
| 405 | `method_not_allowed` | метод не поддерживается, допустимые — в `Allow` |
| 413 | `payload_too_large` | тело больше 16 КБ |
| 415 | `unsupported_media_type` | тело не `application/json` |
| 429 | `queue_full` | в очереди уже `CUTCRAFT_QUEUE_LIMIT` запусков, `Retry-After: 60` |
| 429 | `daily_limit` | исчерпан дневной лимит живых запусков, сброс в 00:00 UTC |
| 503 | `service_unavailable` | запуски невозможны, причина — в `message` и `health.problem` |
| 500 | `internal_error` | непредвиденная ошибка сервиса, подробности только в журнале сервера |

Ошибка самого запуска — это не ошибка API: `GET /runs/{id}` отвечает `200`, а причина лежит в `run.error`.

## Ограничения

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `CUTCRAFT_ACCESS_CODE` | — | код доступа; обязателен, если сервис слушает не только localhost |
| `CUTCRAFT_QUEUE_LIMIT` | 5 | сколько запусков может ждать в очереди, не считая выполняемого |
| `CUTCRAFT_DAILY_LIVE_RUNS` | 20 | живых запусков в сутки по UTC, считаются по `request.json` |
| `CUTCRAFT_SOURCES` | `data/sources` | папка комплектов |
| `CUTCRAFT_RUNS` | `output/service` | папка запусков |
| `CUTCRAFT_DEMO=1` | — | то же, что `--demo` |

Бюджет каждого запуска — [лимиты RunContext](CONTRACTS.md#контекст-запуска-и-бюджет): 300 с на весь запуск, до 6 попыток к моделям, до 2 повторов на запуск и 1 на вызов, до 120 с на запрос. Запуски идут строго по одному, поэтому бюджеты не делят время.

Очередь живёт в памяти процесса. После перезапуска сервиса незавершённые запуски получают `failed` с `internal_error` и пояснением «Сервис перезапущен до завершения запуска».

## Пример

```bash
code=...   # код доступа из чата команды
base=http://127.0.0.1:8000/api/v1
curl -s -H "X-Access-Code: $code" $base/sources
curl -s -H "X-Access-Code: $code" -H 'Content-Type: application/json' \
  -d '{"source_id": "open-culture-voices", "task": "Make a short explaining what Open Culture Voices is"}' $base/runs
curl -s -H "X-Access-Code: $code" $base/runs/<run_id>
curl -s -H "X-Access-Code: $code" $base/runs/<run_id>/report -o report.html
```

## Проверка формы без моделей

`scripts/form_check.py` поднимает тот же сервис, но вместо OpenRouter отвечает сценарием, выбранным словом в задании: `сценарий:принят` (по умолчанию), `сценарий:доработка`, `сценарий:замечание`, `сценарий:без-изменений`, `сценарий:пояснение` (изменено только `selection_reason`), `сценарий:человек`, `сценарий:ошибка-ответа`, `сценарий:таймаут`, `сценарий:повторы`. Так в форме проверяются все ветки остановки: статус, причина, ссылка на отчёт и сам отчёт. Запуски пишутся в `output/form_check/` с `mode: "scripted"` в `request.json`, `run.json`, ответе API и `health`, модель — `form-check/scripted:free`, отчёт помечен «Сценарные ответы». В дневной лимит живых запусков они не входят, `rating_kit.py` и `experiment.py` их не принимают.

```bash
python3 scripts/form_check.py --port 8010 [--access-code тестовый-код]
```
