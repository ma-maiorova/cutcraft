# Локальный API CutCraft

`service.py` запускает отдельную очередь для интеграционных проверок. Публичная студия запускает отдельный процесс `studio.py`, который вызывает `main.run`. Настройки этого API на очередь студии не влияют.

Запустите `python3 service.py --demo` для проверки без OpenRouter. Команда `python3 service.py` включает живые модели. По умолчанию API слушает 127.0.0.1 на порту 8000. При доступе вне localhost обязателен код доступа. Передайте его в заголовке `X-Access-Code` или создайте сессию. При включённой авторизации без входа доступны проверка состояния сервера и вход.

## Маршруты

Префикс всех маршрутов — `/api/v1`. Ответы JSON содержат `schema_version` со значением `1.0`.

| Метод и путь | Результат |
|---|---|
| `GET /health` | 200, готовность, режим и лимиты |
| `POST /session` | 204, cookie после передачи JSON с полем access_code |
| `DELETE /session` | 204, завершение сессии |
| `GET /sources` | 200, массив sources с source_id, title, source_duration, assets_are_real, verification_state и notes |
| `POST /runs` | 202, run_id, state=queued, status_url и заголовок Location |
| `GET /runs` | 200, массив runs с расширенными сведениями о последних запусках |
| `GET /runs/{run_id}` | 200, run_id, source_id, task, mode, state, result_status, created_at, started_at, finished_at, report_url и error |
| `GET /runs/{run_id}/artifacts/report` | 200, самодостаточный HTML с кадрами |
| `GET /runs/{run_id}/artifacts/short` | 200, MP4 при наличии. Локальная API-очередь автоматически видео не собирает |

Для создания задания отправьте JSON до 16 КиБ. Допускаются только source_id и непустой task до 4000 символов после удаления крайних пробелов. Повторный POST создаёт новое задание.

```bash
curl -s http://127.0.0.1:8000/api/v1/sources
curl -s http://127.0.0.1:8000/api/v1/runs -H 'Content-Type: application/json' \
  -d '{"source_id":"open-culture-voices","task":"Зачем музеям открывать свои коллекции?"}'
```

Опрашивайте status_url раз в две секунды до finished. Даже при result_status=failed запрос состояния возвращает HTTP 200 и сведения об ошибке запуска. Ссылка report_url появляется при наличии отчёта, включая частичный.

## Ошибки запроса

В объекте error передаются code, message и retry_after_seconds. Для queue_full задержка равна 5 секундам и совпадает с Retry-After. Для остальных ошибок значение равно null.

| HTTP | Коды |
|---|---|
| 400, 405 | invalid_request |
| 401 | unauthorized |
| 404 | source_not_found, run_not_found, artifact_not_found, invalid_request |
| 413, 415 | payload_too_large, unsupported_media_type |
| 429 | queue_full, daily_limit |
| 500, 503 | internal_error, service_unavailable |

## Ограничения

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `CUTCRAFT_ACCESS_CODE` | — | код доступа; обязателен, если сервис слушает не только localhost |
| `CUTCRAFT_QUEUE_LIMIT` | 2 | сколько запусков может ждать в очереди, не считая выполняемого |
| `CUTCRAFT_DAILY_LIVE_RUNS` | 20 | живых запусков в сутки по UTC, считаются по `request.json` |
| `CUTCRAFT_SOURCES` | `data/sources` | папка комплектов |
| `CUTCRAFT_RUNS` | `output/service` | папка запусков |
| `CUTCRAFT_DEMO=1` | — | то же, что `--demo` |

Подробнее о [лимитах запуска](CONTRACTS.md#контекст-запуска-и-бюджет).

## Проверка API без моделей

`scripts/form_check.py` поднимает тот же сервис, но вместо OpenRouter отвечает сценарием, выбранным словом в задании: `сценарий:принят` (по умолчанию), `сценарий:доработка`, `сценарий:замечание`, `сценарий:без-изменений`, `сценарий:пояснение` (изменено только `selection_reason`), `сценарий:человек`, `сценарий:ошибка-ответа`, `сценарий:таймаут`, `сценарий:повторы`. Так через API проверяются все ветки остановки: статус, причина, ссылка на отчёт и сам отчёт. Запуски пишутся в `output/form_check/` с `mode: "scripted"` в `request.json`, `run.json`, ответе API и `health`, модель — `form-check/scripted:free`, отчёт помечен «Сценарные ответы». В дневной лимит живых запусков они не входят, `rating_kit.py` и `experiment.py` их не принимают.

```bash
python3 scripts/form_check.py --port 8010
```
