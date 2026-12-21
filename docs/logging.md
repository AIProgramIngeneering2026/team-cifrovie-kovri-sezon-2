# Журнал сервиса

Журнал нужен, чтобы по записям восстановить, что происходило с заданием: когда началась попытка, чем
закончилась и почему. Он не заменяет `Job.status` и `Job.error`: источник истины о задании — база,
журнал — история попыток для разбора отказов.

## Формат записи

Каждая запись — один JSON-объект в отдельной строке стандартного вывода (stdout). Обязательные поля:

| Поле      | Что содержит                                                                 |
| --------- | ---------------------------------------------------------------------------- |
| `ts`      | Время записи в UTC, ISO 8601 с миллисекундами: `2026-12-20T10:15:30.123+00:00` |
| `level`   | Уровень: `DEBUG`, `INFO`, `WARNING`, `ERROR`                                  |
| `logger`  | Имя модуля, который сделал запись (`app.dispatcher`)                          |
| `event`   | Машинное имя события (`job.started`); у записей без события — `log`           |
| `message` | Короткое описание для человека, на русском                                    |

Остальные поля зависят от события. Значения полей — только идентификаторы, коды, числа и имена
операций. Параметры задания, результат Tool и тела ответов внешних сервисов в журнал не пишутся: в них
могут быть пользовательские документы и секреты. Если запись сделана при исключении, добавляется поле
`exc` — трасса стека.

Уровень задаёт переменная окружения `LOG_LEVEL` (по умолчанию `INFO`).

## События Job

События пишет Dispatcher (`app.dispatcher`) — единственное место, где начинается и заканчивается
попытка ([architecture.md](architecture.md), §3). Общие поля всех событий Job:

| Поле        | Что содержит                                                               |
| ----------- | -------------------------------------------------------------------------- |
| `job_id`    | Идентификатор задания                                                      |
| `operation` | Тип операции (`asleep`, `fetch`); `null`, если попытка не начиналась       |
| `attempt`   | Номер попытки очереди, начиная с 1                                         |

| Событие        | Уровень | Когда                                                                                     | Поля события                          |
| -------------- | ------- | ----------------------------------------------------------------------------------------- | ------------------------------------- |
| `job.started`  | INFO    | Job перешла в `running`, попытка начата ([job-lifecycle.md](job-lifecycle.md))             | —                                     |
| `job.finished` | INFO    | Tool вернул результат, Dispatcher передал его на запись                                    | `outcome=finished`, `duration_ms`     |
| `job.failed`   | WARNING | Предусмотренный отказ: `ToolError`, `unknown_type`, `invalid_params`, `timeout` после последней попытки, `worker_lost`, `internal_error` | `outcome=failed`, `error_code`, `duration_ms` |
| `job.retry`    | WARNING | Попытка не дала итога, очередь повторит задание: таймаут не последней попытки или итог не записан в базу | `outcome=retry`, `error_code`, `duration_ms` |
| `job.cancelled`| INFO    | Выполнение прервано отменой задания (ADR-0002)                                            | `outcome=cancelled`, `duration_ms`    |
| `job.skipped`  | INFO    | Попытка не начата: статус задания не допускает выполнения (отменено, завершено, удалено, предыдущая попытка ещё может работать) | — |

Правила:

- У каждой начатой попытки (`job.started`) ровно одно событие завершения: `job.finished`, `job.failed`,
  `job.retry` или `job.cancelled`.
- `job.failed` с `error_code=worker_lost` пишется без `job.started`: попытка не начинается, тип операции
  неизвестен, `operation` — `null`.
- `error_code` — тот же код, что попадает в `Job.error.code` ([tool-contract.md](tool-contract.md), §4).
  Текст ошибки и `details` в событие не входят.
- `duration_ms` — время от `job.started` до события завершения в миллисекундах.
- `job.finished` означает, что Tool закончил работу. Если задание успели отменить, Job результат
  отбрасывает ([job-lifecycle.md](job-lifecycle.md)) — итог задания смотрят в `Job.status`.

Пример успешной попытки:

```json
{"ts": "2026-12-20T10:15:30.120+00:00", "level": "INFO", "logger": "app.dispatcher", "event": "job.started", "message": "Попытка задания начата", "job_id": "4f0c…", "operation": "asleep", "attempt": 1}
{"ts": "2026-12-20T10:15:31.125+00:00", "level": "INFO", "logger": "app.dispatcher", "event": "job.finished", "message": "Попытка задания завершена успешно", "job_id": "4f0c…", "operation": "asleep", "attempt": 1, "outcome": "finished", "duration_ms": 1005}
```

## События предложений агента

События пишет `ProposalService` (`app.services.proposals`) — сценарий «агент предлагает, оператор
решает» ([proposal-contract.md](proposal-contract.md)). У каждой записи — `request_id` своего
HTTP-запроса: запрос анализа и решение оператора — разные запросы, поэтому correlation ID у них разные,
а `job_id` и `proposal_id` общие.

| Событие             | Уровень | Когда                                                        | Поля события                                                      |
| ------------------- | ------- | ------------------------------------------------------------ | ----------------------------------------------------------------- |
| `proposal.created`  | INFO    | Ответ агента прошёл проверку, предложение сохранено          | `job_id`, `proposal_id`, `attempt`, `action`, `confidence`        |
| `proposal.rejected` | WARNING | Агент не ответил вовремя или ответ не прошёл проверку        | `job_id`, `attempt`, `error_code`, `reason`, `fields`             |
| `proposal.decided`  | INFO    | Решение оператора сохранено впервые (повтор того же решения не пишется) | `job_id`, `proposal_id`, `attempt`, `choice`           |

`reason` в `proposal.rejected` — машинный код причины: `timeout`, `agent_error`, `invalid_schema`,
`forbidden_field` (агент пытался записать решение оператора или статус Job), `unknown_action`,
`confidence_out_of_range`, `empty_reason`, `invalid_evidence`, `unknown_evidence_field`,
`evidence_mismatch` (выдуманный факт). `fields` — только имена полей ответа (`evidence[0].value`), без
значений.

Не пишутся: контекст, переданный агенту, обоснование и `evidence` агента, комментарий оператора, URL
и тела ответов `fetch`.

Пример: отказ проверки, затем анализ и решение.

```json
{"level": "WARNING", "logger": "app.services.proposals", "event": "proposal.rejected", "message": "Ответ агента отклонён", "request_id": "analysis-rejected", "job_id": "9c80…", "attempt": 1, "error_code": "proposal_invalid_response", "reason": "evidence_mismatch", "fields": ["evidence[0].value"]}
{"level": "INFO", "logger": "app.services.proposals", "event": "proposal.created", "message": "Предложение агента сохранено", "request_id": "demo-analysis", "job_id": "9c80…", "proposal_id": "b514…", "attempt": 1, "action": "check_upstream_service", "confidence": 0.85}
{"level": "INFO", "logger": "app.services.proposals", "event": "proposal.decided", "message": "Решение оператора сохранено", "request_id": "demo-decision", "job_id": "9c80…", "proposal_id": "b514…", "attempt": 1, "choice": "accept"}
```
