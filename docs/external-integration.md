# Тестирование внешней интеграции

Практика 6. Внешняя операция проекта — `fetch`: параллельный GET списка URL через `HttpAdapter`.
Ответ внешнего сервиса проверяется в адаптере и в исполнителе `FetchTool`.

## Контракт выбранной операции

| Что проверяется | Требование | Реакция проекта |
|---|---|---|
| HTTP-статус | `2xx` | элемент результата `ok: false`, ошибка `http_status` |
| Обязательный заголовок | `Content-Type` не пустой | элемент результата `ok: false`, ошибка `contract_violation` |
| Тело при `Content-Type: application/json` | корректный JSON | элемент результата `ok: false`, ошибка `invalid_body` |

Адаптер `HttpxAdapter` читает тело целиком, затем проверяет статус и обязательные заголовки
(`src/app/infrastructure/http.py`). Нарушение контракта — это `HttpAdapterError` с кодом
`http_status` или `contract_violation`, а не успешный ответ. Ошибки контракта не повторяются:
повтор лечит только временные сбои — `network_error`, `timeout`, ответы `429`, `502`, `503`, `504`.

`FetchTool` (`src/app/tools/fetch.py`) превращает ошибку адаптера в элемент результата. Задание
остаётся `finished`, потому что недоступный URL — часть результата `fetch`, но пользователь видит
`ok: false` и причину, а не успешные данные.

## Успешный вызов (6.1)

Задание `fetch` создаётся через API приложения с адаптером по умолчанию (`HttpxAdapter`, как в
рабочей сборке). Адрес внешнего сервиса подменяется адресом fake в `params.urls`. Тест проверяет,
что запрос дошёл до fake и что задание `finished` с ожидаемым результатом в `GET /api/tasks/{id}`:
`src/tests/api/test_external_fetch_api.py`.

## Ограничение ожидания (6.4) и повторы (6.5)

Значения — в [tool-contract.md](tool-contract.md) §7 (`fetch`): подключение 5 с, порция ответа
10 с, попытка 15 с, бюджет URL 40 с; повторяются `network_error`, `timeout`, `429`, `502`–`504`,
не больше 2 повторов и только если следующая попытка помещается в остаток бюджета. Реализация —
`HttpxAdapter.get` и `HttpxAdapter._attempt` (`src/app/infrastructure/http.py`). Все пределы
задаются параметрами конструктора, поэтому тесты проверяют те же правила на долях секунды.

Тесты — `src/tests/external/test_timeouts_retries.py`:

| Тест | Сценарий fake | Что проверяется |
|---|---|---|
| `test_6_4_hanging_service_gives_timeout_item_and_job_finishes_within_budget` | ответ задерживается на 30 с | элемент `timeout`, задание `finished` в пределах бюджета, 3 попытки |
| `test_6_4_slow_body_is_cut_by_attempt_timeout_although_each_chunk_is_in_time` | тело по байту каждые 0,1 с | таймаут чтения не срабатывает, попытку прерывает её предел |
| `test_6_5_temporary_failure_is_retried_and_succeeds` | `503`, затем `200` | повтор успешен, fake получил 2 запроса |
| `test_6_5_dropped_connection_is_retried_and_succeeds` | обрыв соединения, затем `200` | повтор успешен |
| `test_6_5_permanent_failure_is_not_retried` | `404` | повтора нет: 1 запрос |
| `test_6_5_retries_stop_at_limit` | всегда `503` | 3 запроса и ошибка `http_status` |
| `test_6_5_retry_is_not_started_when_it_does_not_fit_into_budget` | ответ задерживается, бюджет мал | третья попытка не начинается, хотя повторов разрешено 5 |

`fetch` выполняет только GET, у которого нет побочных эффектов, поэтому повтор не требует защиты
от дубликатов на стороне внешнего сервиса.

## Управляемый fake-сервис

`src/tests/external/fake_service.py` поднимает обычный HTTP-сервер на `127.0.0.1` со свободным портом.
Маршруты:

| Маршрут | Ответ | Назначение |
|---|---|---|
| `/ok` | `200`, `application/json`, валидный JSON | успешный вызов |
| `/missing-content-type` | `200`, тело есть, `Content-Type` отсутствует | нарушение контракта заголовков (6.2) |
| `/unavailable` | `503`, `application/json`, тело ошибки | нарушение контракта статуса (6.2) |
| `/invalid-json` | `200`, `application/json`, тело `{"value": 1` | ошибочное содержимое при валидных статусе и заголовках (6.3) |

Тест может задать ответы для своего пути: `fake_service.route(path, *responses)` возвращает URL;
ответы выдаются по порядку, последний повторяется. У ответа `Route` есть `delay` (пауза перед
заголовками — зависший сервис), `chunk_delay` (тело по байту — медленный ответ); `drop()` — обрыв
соединения без ответа.

Сервер запускается фикстурами `fake_service` и `fake_service_url` из `src/tests/external/conftest.py`.
Fake ведёт журнал запросов: `requests` и `request_count(path)`. Тест 6.2 проверяет, что нарушение
контракта не повторяется, даже когда адаптер настроен на два повтора. Тесты не ходят в интернет и не
требуют учётных данных поставщика, поэтому работают в чистом клоне.

## Запуск

```bash
uv run pytest -m integration --no-cov
```

Та же команда выполняется отдельным шагом в CI (`.github/workflows/ci.yml`). Полный прогон
`uv run pytest` включает эти тесты и проверяет общий порог покрытия.

## Регрессионный сценарий (6.3)

```gherkin
Feature: Ответ внешнего сервиса с валидными статусом и заголовками
  Сервис может вернуть 200 OK и Content-Type: application/json, но тело не будет JSON.
  Пользователь не должен получить такие данные как успешный результат.

  Scenario: Невалидный JSON не выдаётся за успешный ответ
    Given fake-сервис отвечает 200 OK и Content-Type: "application/json"
    And тело ответа равно "{\"value\": 1"
    When задание fetch запрашивает этот URL через адаптер
    Then элемент результата для URL имеет ok: false
    And код ошибки равен "invalid_body"
    And тело результата равно null
```

Тест: `src/tests/external/test_response_contract.py::test_6_3_invalid_json_with_valid_headers_is_not_successful_result`.

| Прогон | Что произошло | Команда |
|---|---|---|
| До исправления | `ok: true`, тело `{"value": 1` отдано текстом, `error: null` — тест падает на `assert True is False` | `uv run pytest -m integration --no-cov` |
| После исправления | `ok: false`, `error.code: invalid_body`, тело `null` — тест проходит | `uv run pytest -m integration --no-cov` |

Проверка «до» выполнялась с временно возвращённым старым разбором тела в `_parse_body`:
`ValueError` от `json.loads` перехватывался и тело молча отдавалось текстом. Проверка «после» —
на текущем коде, где невалидный JSON при `Content-Type: application/json` становится элементом
результата с `ok: false` и кодом `invalid_body`.
