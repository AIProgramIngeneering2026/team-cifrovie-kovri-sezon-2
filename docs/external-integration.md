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
повтор лечит только временные сбои `network_error` и `timeout`.

`FetchTool` (`src/app/tools/fetch.py`) превращает ошибку адаптера в элемент результата. Задание
остаётся `finished`, потому что недоступный URL — часть результата `fetch`, но пользователь видит
`ok: false` и причину, а не успешные данные.

## Управляемый fake-сервис

`src/tests/external/fake_service.py` поднимает обычный HTTP-сервер на `127.0.0.1` со свободным портом.
Маршруты:

| Маршрут | Ответ | Назначение |
|---|---|---|
| `/ok` | `200`, `application/json`, валидный JSON | успешный вызов |
| `/missing-content-type` | `200`, тело есть, `Content-Type` отсутствует | нарушение контракта заголовков (6.2) |
| `/unavailable` | `503`, `application/json`, тело ошибки | нарушение контракта статуса (6.2) |
| `/invalid-json` | `200`, `application/json`, тело `{"value": 1` | ошибочное содержимое при валидных статусе и заголовках (6.3) |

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
