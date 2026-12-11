# Сервис асинхронного выполнения заданий — инструкции для агентов

Сервис ставит длительные операции в очередь и выполняет их в фоне: задание (Job) → очередь ARQ (Redis) → воркер →
Registry → Tool (`asleep`, `fetch`, `file_checksum`, `page_digest`) → результат; статусы — по WebSocket, запуск по
расписанию — через Schedule. Учебный командный проект курса «Программная инженерия» (команда cifrovie-kovri-sezon-2,
задания — репозиторий Zadania).

## Спецификация — источник истины
Порядок: `README.md` (замысел и границы) → `docs/requirements.md` (сценарии 1–9, ошибочные сценарии, критерии) →
`docs/job-lifecycle.md` → `docs/architecture.md` и `docs/adr/` → контракты `docs/api/openapi.yaml`, `docs/tool-contract.md`
→ код → тесты. Решения команды — `docs/product/decisions/`.
- Поведение, которого нет в спецификации, в код не попадает: сначала спецификация (скилл `spec-dd`).
- Неясно или противоречиво — протокол решений (скилл `decision-protocol`), не догадка.

## Процесс (CONTRIBUTING.md)
- Любая работа начинается с issue с исполнителем. В `main` — только через PR; squash and merge; вливает автор после review.
- Ветки `<тип>/<issue>-<slug>`, коммиты и названия PR — `<тип>: <что сделано>` на русском, в повелительном наклонении; в PR — `Closes #N`.
- В команде двое, рецензент — другой участник (поле `reviewer` в `.harness/config.toml`). Review — по существу, комментариями к строкам.
- Перед PR — `scripts/harness/check.sh` (тесты харнеса, ссылки в документах, OpenAPI, независимость ядра, ruff, basedpyright, pytest).
- Нельзя без человека: push в `main`, force-push, удаление веток, данных и ресурсов, сброс незакоммиченных изменений. Правила — в `scripts/harness/guard.py` (как PreToolUse-хук пока не подключён: в репозитории нет `.claude/settings.json`).
- Секреты — только имена переменных; значения не выводить и не коммитить.

## Код
- Python 3.14, uv, FastAPI, ARQ + Redis, PostgreSQL + SQLAlchemy (async) + Alembic, httpx; проверки — ruff, basedpyright, pytest.
- Ядро — `src/app/domain/`: без импортов FastAPI, SQLAlchemy, Redis/ARQ, httpx и драйверов БД.
- Слои: `endpoints → services → repositories → infrastructure`.
- Переходы Job проверяет сам Job (`docs/job-lifecycle.md`); воркер не знает конкретных Tool; новый Tool — регистрацией в Registry (`docs/tool-contract.md` §8).
- Тесты называются по критериям: `test_s1_2_…` (сценарий 1, критерий 2), ошибочные сценарии — `test_e2_…`, злодейства — `test_z3_…`.
- Документы и сообщения — на русском, идентификаторы — на английском.

## Харнес (docs/harness/README.md)
| Команда | Что делает |
|---|---|
| `/practice [pN]` | Очередная практика целиком: задание → спецификация → задачи → свои PR → review → вливание → аудит → отчёт |
| `/practice-status [pN]` | Состояние практики и следующий шаг каждого участника |
| `/implement-issue <N>` | Одна задача по спецификации до PR |
| `/review-pr <N> [--cross]` | Содержательное review, в том числе перекрёстное |
| `/practice-report pN` | Отчёт `teams/cifrovie-kovri-sezon-2/pN.md` в Zadania из fork |
| `/interview [pending\|тема\|feature …\|next]` | Агент спрашивает команду и записывает решения |
| `/clarify <текст\|#issue>` | Команда уточняет или меняет требование: impact analysis, решение, правка спецификации |
| `/inbox` | Ответы `/answer` и запросы `change-request` из GitHub |

Режим `HARNESS_MODE=autonomous` (запуск `scripts/harness/run.sh`) — человека нет: вопросов не задавать, действовать по протоколу решений; команды запускать по одной, без цепочек `;` `&&` `|` (разрешение проверяется для каждой части); GitHub — только через `gh`. Всё, что агент пишет в GitHub, начинается с `<!-- harness -->`.
