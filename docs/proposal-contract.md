# Контракт предложения агента и решения оператора

Контракт практики 8 (пункт 8.2) для выбранной операции `fetch`. План изменения и границы —
[agent-proposal-plan.md](agent-proposal-plan.md), HTTP-контракт — [api/openapi.yaml](api/openapi.yaml)
(операции `requestTaskProposal`, `getTaskProposal`, `decideProposal`).

Сценарий работает только с завершённой попыткой `fetch`: `finished` (есть `result`) или `failed`
(есть `error`). Агент — локальный mock, реализующий контракт `Tool`; LLM, внешняя сеть и платные
API не используются. Обычное чтение `GET /api/tasks/{task_id}` анализ не запускает и не меняет
Job.

## 1. Вход Tool: `ProposalAgentInput`

Tool получает только разрешённый контекст, который собирает `ProposalService`. Модель закрыта:
лишние поля запрещены (`additionalProperties: false` / `extra="forbid"`).

| Поле | Тип | Правила |
|---|---|---|
| `job_id` | string (UUID) | Идентификатор задания |
| `operation` | string | Только `fetch` |
| `status` | string | Только `finished` или `failed` |
| `attempt` | integer | Сквозной номер завершённой попытки, не меньше 1 |
| `finished_at` | string (date-time) | Время завершения попытки, UTC |
| `result` | array или `null` | Для `finished` — 1–20 элементов; для `failed` — `null` |
| `error` | object или `null` | Для `failed` — `{code}`; для `finished` — `null` |

Элемент `result[]` (`ProposalFetchItem`):

| Поле | Тип | Правила |
|---|---|---|
| `url` | string | `http(s)`-адрес, очищенный от `userinfo`, query-строки и fragment |
| `ok` | boolean | Успешен ли запрос этого URL |
| `status_code` | integer или `null` | Код ответа; `null`, если ответа не было |
| `content_type` | string или `null` | Нормализованный media type без параметров |
| `error_code` | string или `null` | `null` при `ok: true`; иначе `http_status`, `contract_violation`, `invalid_body`, `network_error`, `timeout`, `too_large` |

`error.code` — код ошибки `Job.error` из [api/openapi.yaml](api/openapi.yaml) (`TaskError`):
`timeout`, `worker_lost`, `invalid_params`, `unknown_type`, `internal_error` и коды отказа Tool.

Пример входа для успешного `fetch`, где второй URL ответил 503:

```json
{
  "job_id": "7d3f2a10-5b8c-4e6f-9a1d-2c4b6e8f0a12",
  "operation": "fetch",
  "status": "finished",
  "attempt": 1,
  "finished_at": "2026-11-15T10:00:03Z",
  "result": [
    {
      "url": "https://api.example.com/a",
      "ok": true,
      "status_code": 200,
      "content_type": "application/json",
      "error_code": null
    },
    {
      "url": "https://down.example.com/data",
      "ok": false,
      "status_code": 503,
      "content_type": "text/plain",
      "error_code": "http_status"
    }
  ],
  "error": null
}
```

Пример входа для `failed`:

```json
{
  "job_id": "9b2c1d3e-4f5a-4b6c-8d7e-9f0a1b2c3d4e",
  "operation": "fetch",
  "status": "failed",
  "attempt": 1,
  "finished_at": "2026-11-15T10:00:09Z",
  "result": null,
  "error": {"code": "timeout"}
}
```

**Не передаются агенту:** `name`, `user_id`, `schedule_id`, `idempotency_key`, сырые `params`,
заголовки и cookie, API-ключи, тела ответов `fetch` (`body`), текст `error.message`, произвольные
`error.details`, данные других заданий. Query-строка, fragment и `userinfo` из URL удаляются до
передачи.

## 2. Выход Tool: `ProposalAgentAdvice`

Агент возвращает только четыре поля. Любое дополнительное поле, в том числе `decision`,
`operator_decision`, `job_status`, `status` или `accepted`, отклоняется.

| Поле | Тип | Правила |
|---|---|---|
| `action` | string | Закрытый перечень из таблицы ниже |
| `reason` | string | Непустое после `strip()` обоснование, не длиннее 2000 символов |
| `evidence` | array | 1–20 фактов `{field, value}` из входного контекста |
| `confidence` | number | От 0 до 1 включительно |

Закрытый перечень `action` (`ProposalAction`):

| Значение | Смысл для `fetch` |
|---|---|
| `retry_failed_urls` | Повторить запрос только к URL с временной ошибкой; запуск остаётся за оператором |
| `check_upstream_service` | Проверить доступность/состояние внешнего сервиса (5xx, `network_error`) |
| `check_response_contract` | Проверить `Content-Type`, JSON или лимит размера (`contract_violation`, `invalid_body`, `too_large`) |
| `manual_review` | Разобрать результат или ошибку вручную |
| `no_action` | Все URL обработаны успешно, вмешательство не требуется |

`evidence[]` содержит только `field` и `value`:

- `field` — путь к полю входного контекста: корневое поле (`job_id`, `operation`, `status`,
  `attempt`, `finished_at`), `error.code` или поле элемента `result[i].<поле>`;
- `value` — скалярное JSON-значение (`string`, `number`, `boolean`), строго совпадающее со
  значением по этому пути. Неизвестный путь, путь к объекту/массиву, несовпадение значения или
  различие типов (`true` и `1`) — ошибка проверки;
- проверяется **каждый** элемент `evidence`, пустой список не допускается.

Пример корректного ответа агента для входа выше:

```json
{
  "action": "check_upstream_service",
  "reason": "Второй URL ответил 503. Перед повтором проверьте доступность внешнего сервиса.",
  "evidence": [
    {"field": "result[1].ok", "value": false},
    {"field": "result[1].status_code", "value": 503},
    {"field": "result[1].error_code", "value": "http_status"}
  ],
  "confidence": 0.9
}
```

Даже при `confidence = 1` совет не принимается автоматически: сервис сохраняет предложение со
статусом `pending_decision`, решение принимает оператор.

## 3. Проверка ответа и ошибки

Проверки выполняются до сохранения предложения:

1. Схема ответа: `action` из закрытого перечня, `reason` непустой после `strip()`, `confidence`
   в `[0, 1]`, `evidence` непустой, лишние поля запрещены.
2. Семантическая проверка `evidence`: каждый `field` есть в разрешённом контексте, значение
   скалярное и строго равно значению в контексте.
3. Таймаут вызова mock Tool (`Tool.timeout_seconds`; для mock — 5 секунд).

| Ситуация | HTTP | `error.code` | Что с предложением и Job |
|---|---|---|---|
| Ответ не прошёл схему, запрещённое действие, пустой `reason`, неверный `evidence`, лишнее поле решения/статуса, `confidence` вне диапазона | `502` | `proposal_invalid_response` | Предложение не сохраняется; Job не меняется; анализ можно повторить |
| Истекло время ожидания Tool | `504` | `proposal_timeout` | Предложение не сохраняется; Job не меняется; анализ можно повторить |
| Для попытки уже есть предложение | `200`/`201` по операции запроса | — | Возвращается сохранённое предложение, повторного сохранения нет |

Ответ с ошибкой имеет единый формат `Error`; `details` содержит `task_id` и `attempt` (для
`proposal_timeout` и `proposal_invalid_response`). Текст ошибки не раскрывает содержимое ответа
агента и пользовательские данные.

## 4. Операции API

Все операции требуют действующих правил доступа: используются зависимость `current_user` и
проверка владельца задания. Несуществующее, чужое или удалённое задание/предложение дают `404`
`not_found` без раскрытия существования. Ошибки — в формате `Error`.

### 4.1. Запрос анализа: `POST /api/tasks/{task_id}/proposal`

Тело запроса не требуется. Сервис:

1. Проверяет доступность задания и владельца.
2. До вызова агента проверяет `type == "fetch"` и статус `finished` или `failed`:
   - `created`, `running`, `cancelled` — `409 task_not_finished` (`details`: `task_id`, `status`);
   - другой тип — `422 unsupported_operation` (`details`: `task_id`, `type`);
   - неизвестное/чужое/удалённое задание — `404 not_found`.
3. Собирает контекст по белому списку из раздела 1 и вызывает mock Tool.
4. Проверяет ответ по разделу 3. Валидный ответ сохраняется один раз для пары
   `task_id + attempt` со статусом `pending_decision`.
5. При повторном запросе для той же попытки возвращает `200` с тем же `id` и содержанием.
   При двух одновременных запросах уникальность `(job_id, attempt)` гарантирует один сохранённый
   объект; оба клиента получают его `id` и одинаковое содержание.

Ответы: `201` — предложение создано, `200` — уже существовало; `401`, `404`, `409`, `422`,
`500`, `502`, `503`, `504`.

Пример ответа `201`:

```json
{
  "id": "9b2c1d3e-4f5a-4b6c-8d7e-9f0a1b2c3d4e",
  "task_id": "7d3f2a10-5b8c-4e6f-9a1d-2c4b6e8f0a12",
  "attempt": 1,
  "status": "pending_decision",
  "action": "check_upstream_service",
  "reason": "Второй URL ответил 503. Перед повтором проверьте доступность внешнего сервиса.",
  "evidence": [
    {"field": "result[1].ok", "value": false},
    {"field": "result[1].status_code", "value": 503},
    {"field": "result[1].error_code", "value": "http_status"}
  ],
  "confidence": 0.9,
  "created_at": "2026-11-15T10:01:00Z",
  "decision": null
}
```

### 4.2. Чтение предложения и решения: `GET /api/tasks/{task_id}/proposal`

Возвращает предложение и решение по ID задания. По умолчанию читается текущая попытка задания;
необязательный query-параметр `attempt` (целое ≥ 1) позволяет прочитать конкретную попытку.
Операция только читает БД и никогда не запускает агента и не создаёт предложение.

- `200` — объект `Proposal` (пример выше); если решение уже есть, `status` равен `accepted` или
  `rejected`, а `decision` заполнен:

```json
{
  "status": "accepted",
  "decision": {
    "choice": "accept",
    "comment": "Сверю с журналом провайдера",
    "decided_at": "2026-11-15T12:00:00Z"
  }
}
```

  (фрагмент; остальные поля `Proposal` сохраняются).
- `404 not_found` — задание не найдено, чужое или удалено.
- `404 proposal_not_found` — задание видно, но для запрошенной (или текущей) попытки предложения
  ещё нет; `details`: `task_id`, `attempt`.
- `422 validation_error` — неверный query `attempt`; `401`, `500`, `503`.

### 4.3. Решение оператора: `POST /api/proposals/{proposal_id}/decision`

Тело запроса (`ProposalDecisionRequest`):

```json
{
  "choice": "accept",
  "comment": "Сверю с журналом провайдера"
}
```

- `choice` — только `accept` («принять») или `reject` («отклонить»).
- `comment` — обязательный, непустой после `strip()`, не длиннее 2000 символов; хранится и
  сравнивается в обрезанном виде. Пустой или отсутствующий комментарий — `422 validation_error`.
- `decided_at` определяет сервер (UTC), клиент его не передаёт.

Правила:

1. Пока предложения нет, принять решение нельзя: неизвестный/чужой `proposal_id` или удалённое
   задание — `404 not_found`.
2. Первое сохранённое решение окончательно. В одной транзакции сохраняются `choice`, `comment`,
   `decided_at` и статус предложения `accepted`/`rejected`. Решение и комментарий хранятся
   отдельно от ответа агента.
3. Повтор того же запроса (тот же `choice` и тот же обрезанный `comment`) возвращает `200` с
   прежними `decision.choice`, `decision.comment` и `decided_at` — без изменения времени.
4. Другой `choice` или другой `comment` после сохранения — `409 proposal_already_decided`;
   сохранённое решение не меняется.
5. Два одновременных противоположных решения: уникальность решения по `proposal_id` и
   транзакция сохраняют ровно одно; второй запрос получает `409`, при чтении виден победивший
   вариант.

Ответы: `200` — `Proposal` с решением; `401`; `404 not_found`; `409 proposal_already_decided`;
`422 validation_error`; `500`, `503`.

Принятие совета фиксирует только согласие оператора: сервис не выполняет предложенное действие,
не запускает `fetch` повторно, не ставит Job в очередь и не меняет `status`, `result`, `error`
задания. Счётчик вызовов внешней HTTP-операции остаётся прежним.

## 5. Хранение и атомарность (связь с 8.4)

- `job_proposals`: `id`, `job_id`, `attempt`, `action`, `reason`, `evidence` (JSON),
  `confidence`, `status` (`pending_decision` / `accepted` / `rejected`), `created_at`;
  уникальное ограничение `(job_id, attempt)`.
- `proposal_decisions`: `proposal_id` (PK), `choice`, `comment`, `decided_at`; одна запись
  решения на предложение.
- Статус предложения меняется в той же транзакции, что и вставка решения. Таблица `jobs` не
  изменяется; старый клиент читает прежние `Task.status`, `Task.result`, `Task.error`.

## 6. Сводка кодов ошибок API

| HTTP | `error.code` | Когда |
|---|---|---|
| `404` | `not_found` | Задание или предложение не найдено, чужое или удалено |
| `404` | `proposal_not_found` | У видимого задания нет предложения для текущей/указанной попытки |
| `409` | `task_not_finished` | Анализ запрошен для `created`, `running` или `cancelled` |
| `409` | `proposal_already_decided` | Попытка записать другое решение или другой комментарий |
| `422` | `unsupported_operation` | Анализ запрошен не для `fetch` |
| `422` | `validation_error` | Неверный query `attempt`, пустой/слишком длинный комментарий, лишние поля тела |
| `502` | `proposal_invalid_response` | Ответ mock-агента не прошёл проверку |
| `504` | `proposal_timeout` | Истекло время ожидания mock-агента |
