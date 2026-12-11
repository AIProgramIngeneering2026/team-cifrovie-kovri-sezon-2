# Что предложил ИИ: пропущенные крайние случаи

Пункт 5.6 практики p5 (issue #55). Модели передали код ядра и список уже покрытых сценариев и попросили найти
пропущенные крайние случаи. По каждой находке ниже — добавленный тест или объяснение, почему она неприменима.
Тесты — в [src/tests/test_ai_edge_cases.py](../src/tests/test_ai_edge_cases.py); стратегия тестирования —
[testing.md](testing.md).

## Модель

Claude Opus 5.5 через Claude Code, 2026-12-06. Анализ выполнен по коду ветки `docs/50-testing-strategy`.

## Промпт

Код в промпт передавался файлами целиком; здесь вместо вставки — ссылки.

> Ты — тестировщик сервиса асинхронного выполнения заданий (Python 3.14, FastAPI, очередь, PostgreSQL).
> Задание (Job) ставится в очередь, воркер (Dispatcher) берёт Tool из Registry по типу операции и выполняет его;
> статусы: created → running → finished | failed | cancelled, retry из failed снова ведёт в running.
> Автоматические повторы после сбоя воркера идут внутри running; новую попытку Job принимает, только если её номер
> больше текущего и срок (lease) предыдущей попытки истёк.
>
> Код ядра:
> - [src/app/domain/job.py](../src/app/domain/job.py) — Job, таблица переходов, попытки и их срок;
> - [src/app/domain/tool.py](../src/app/domain/tool.py) — контракт Tool, ToolError, HttpAdapter;
> - [src/app/domain/repository.py](../src/app/domain/repository.py) — хранилище и единица работы;
> - [src/app/registry.py](../src/app/registry.py) — Registry;
> - [src/app/dispatcher.py](../src/app/dispatcher.py) — Dispatcher: таймаут, повтор, исходы;
> - [src/app/tools/asleep.py](../src/app/tools/asleep.py), [src/app/tools/fetch.py](../src/app/tools/fetch.py) — Tool первой версии;
> - [src/app/services/jobs.py](../src/app/services/jobs.py) — JobService, WorkerTasks, recover_unfinished.
>
> Уже покрыто тестами (список ниже, раздел «Что уже было покрыто»).
>
> Найди крайние случаи, которые эти тесты пропускают, в четырёх категориях:
> 1. повторы — повторная доставка, повтор после таймаута или сбоя, повтор пользовательского запроса;
> 2. гонки — параллельные операции над одним заданием, отмена во время записи результата;
> 3. граничные значения — пределы параметров, сроков, номеров попыток, кодов ответа, размеров;
> 4. отказ внешнего сервиса — недоступность очереди, БД, внешнего HTTP, неожиданные исключения адаптера.
>
> Для каждой находки укажи: категорию; конкретный сценарий (ДАНО / КОГДА / ТОГДА) со ссылкой на строку кода;
> ожидаемое по спецификации поведение и фактическое по коду; можно ли проверить юнит-тестом без сети и реального
> времени. Если находка — реальный баг, скажи это прямо. Не предлагай то, что уже покрыто, и не выдумывай
> требования: опирайся на docs/job-lifecycle.md, docs/tool-contract.md, docs/api/openapi.yaml.

## Что уже было покрыто

| Область | Тесты |
|---|---|
| Таблица переходов Job, запрет возврата в `created`, метки времени, очистка ошибки при retry | `src/tests/domain/test_job.py` (`test_c1_…`) |
| Поздний итог попытки до retry и после отмены отклоняется | `test_z4_late_result_of_attempt_before_retry_is_rejected`, `test_c1_late_result_after_cancel_is_rejected` |
| Два Tool в одном Job, повторная доставка во время выполнения | `src/tests/domain/test_villains.py` (`test_z1_…`) |
| Падение воркера, исчерпание попыток (`worker_lost`), таймаут на последней попытке | `test_z2_…` |
| Результат после отмены и удаления, `failed` и `finished` не становятся `finished` повторно | `test_z3_…`, `test_z4_…`, `test_z5_…`, `test_z6_…` |
| Неизвестная операция, неверные параметры, падение и отказ Tool | `src/tests/test_dispatcher.py` |
| Границы `asleep.seconds` (1, 3600), `fetch.urls` (1, 20, 21, повторы, не http), таймаут `asleep` | `src/tests/test_tools.py`, `src/tests/tools/` |
| Недоступный URL и все URL с ошибкой — часть результата; 404 и `too_large` — ошибки элемента | `test_s5_1_…`, `test_s5_2_…`, `test_fetch_http_error_status_and_too_large_are_item_errors` |
| Идемпотентность, ключ другого пользователя, недоступная очередь при создании | `src/tests/services/test_job_service.py`, `src/tests/api/test_errors_api.py` |
| Параллельное создание с одним ключом, атомарность статуса и результата | `src/tests/repositories/test_sql_repository.py` |
| Перезапуск: задание и результат сохраняются, незавершённое выполняется | `src/tests/api/test_tasks_api.py` |
| Критические сценарии 1–11 | [testing.md](testing.md), раздел «Критические сценарии» |

## Находки и решения

Тесты помечены `xfail(strict=True)`, если вскрывают реальный баг: они падают по правильной причине, а когда баг
исправят, `strict` заставит снять пометку. Код в этом PR не менялся.

| № | Категория | Находка | Решение |
|---|---|---|---|
| 1 | повторы | **Баг.** Срок попытки (lease) — самый большой `timeout_seconds` в Registry (`Dispatcher._attempt_lease`), а повтор после таймаута очередь ставит сразу (`InProcessQueue._run`). Если предел попытки меньше lease (у `fetch` 120 с при lease 3630 с от `asleep`; у `asleep` с `seconds < 3600`), Job отклоняет попытку 2 (`Job._can_start_next_attempt`), сообщение очереди заканчивается, и задание остаётся в `running` до перезапуска сервиса. Противоречит критическому сценарию 5 («таймаут ведёт к повтору, затем к `timeout`»). | тест `test_timeout_shorter_than_lease_retries_and_finally_fails_with_timeout`, исправлено в #63 (срок попытки освобождается) |
| 2 | повторы, отказ очереди | **Баг.** `JobService.retry` сначала сохраняет `failed → running`, затем ставит в очередь. Если очередь недоступна — ответ `503`, но задание уже в `running` без сообщения; повтор запроса, который openapi.yaml разрешает («запрос можно повторить позже»), получает `409 invalid_transition`. Задание выполнится только после перезапуска (`recover_unfinished`). | тест `test_retry_after_queue_outage_can_be_repeated_and_job_is_enqueued`, исправлено в #64 (повторный retry снова ставит задание в очередь) |
| 3 | повторы | Сообщение очереди пришло после отмены задания в `created`: Tool не должен запускаться. | тест `test_dispatch_of_job_cancelled_before_start_does_not_run_tool` |
| 4 | гонки | Пользователь отменяет задание между чтением и записью результата воркером: запись воркера получает `ConcurrentUpdate`, перечитывает задание и отбрасывает результат. | тест `test_worker_result_racing_user_cancel_is_dropped_and_job_stays_cancelled` |
| 5 | гонки, граница | Повтор попытки ровно в момент окончания срока и за микросекунду до него (`now >= attempt_deadline`). | тесты `test_next_attempt_exactly_at_lease_deadline_is_accepted`, `test_next_attempt_just_before_lease_deadline_is_rejected` |
| 6 | граничные значения | Восстановление после рестарта: номер попытки ограничен `max_attempts + 1` (даже если `max_attempts` уменьшили), живая попытка ждёт остаток срока, задание после retry начинает попытки с 1, завершённое не ставится. | тест `test_recover_unfinished_caps_attempt_and_waits_for_live_lease` |
| 7 | граничные значения | Коды ответа на границах 2xx в `fetch`: 199 и 300 — ошибка элемента, 200 и 299 — успех. | тест `test_fetch_status_code_on_2xx_boundaries_sets_ok` |
| 8 | граничные значения | Тело с `Content-Type: application/json`, но не JSON, теперь считается ошибкой элемента `invalid_body`, а не успешным текстом; обрезка текста по 64 КБ посреди многобайтового символа не падает. | тесты `test_fetch_invalid_json_with_json_content_type_is_invalid_body`, `test_fetch_text_cut_inside_multibyte_char_is_truncated_without_error`, внешняя регрессия `test_6_3_invalid_json_with_valid_headers_is_not_successful_result` |
| 9 | граничные значения | Адреса, равные после нормализации (`https://example.com` и `https://example.com/`, регистр хоста), считаются повтором. | тест `test_fetch_urls_equal_after_normalization_are_rejected_as_not_unique` |
| 10 | отказ внешнего сервиса | **Баг** (та же причина, что в № 1). БД недоступна при записи результата: Dispatcher пробрасывает ошибку, очередь сразу повторяет, Job отклоняет попытку 2 до конца lease — задание остаётся в `running` до перезапуска. | тест `test_result_write_failure_is_retried_and_job_finally_finishes`, исправлено в #63 |
| 11 | отказ внешнего сервиса | Адаптер HTTP вернул `timeout`: это ошибка элемента результата `fetch`, задание завершается. | тест `test_fetch_adapter_timeout_is_item_error_and_job_finishes` |
| 12 | отказ внешнего сервиса | Адаптер бросил исключение не `HttpAdapterError` (ошибка в коде): из `TaskGroup` выходит `ExceptionGroup`, задание переходит в `failed` с `internal_error` без подробностей исключения. | тест `test_fetch_unexpected_adapter_exception_fails_job_without_leaking_details` |
| 13 | гонки | Два параллельных создания с одним ключом в `InMemoryJobRepository` создают два задания: уникальность ключа проверяется в `add`, а не при `commit`. | неприменимо: хранилище в памяти — только для тестов, приложение использует SQL-хранилище с уникальным индексом; гонка покрыта `test_s1_3_concurrent_requests_with_same_key_create_one_job` |
| 14 | отказ внешнего сервиса | Tool вернул не `BaseModel`: `result.model_dump` вызывается вне `try` в `Dispatcher.dispatch`. | неприменимо: контракт требует экземпляр `result_model` ([tool-contract.md](tool-contract.md) §3), нарушение ловит basedpyright по типу `Tool[P, R]` |
| 15 | повторы | Tool перехватил `asyncio.CancelledError` — отмена не прерывает выполнение. | неприменимо: контракт запрещает глушить `CancelledError` ([tool-contract.md](tool-contract.md) §4), Tool первой версии его не перехватывают; поздний результат после отмены всё равно отбрасывается (`test_z3_late_tool_result_after_cancel_is_dropped`) |
| 16 | гонки | Разные часы у процесса, который начал попытку, и процесса, который восстанавливает задания: срок попытки считается по чужим часам. | неприменимо сейчас: API, воркер и очередь работают в одном процессе (ADR-0002, `InProcessQueue`); пересмотреть при переходе на ARQ с отдельными воркерами |

## Итог

16 находок: 12 закрыты тестами (15 тестовых функций, 18 случаев с параметризацией), из них 3 — реальные баги, отмеченные
`xfail(strict=True)` (№ 1, 2, 10; у № 1 и № 10 общая причина); 4 неприменимы. Исправление багов — отдельные задачи:
код в этом PR не меняется, чтобы тесты зафиксировали поведение до исправления.
