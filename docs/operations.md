# Эксплуатация: запуск, хранилище, миграции, перенос данных

## Запуск в Docker

`docker compose up --build -d` поднимает два сервиса из `compose.yaml`:

- `db` — PostgreSQL 17, данные в томе `pgdata`, готовность — `pg_isready`;
- `app` — образ из `Dockerfile`: зависимости по `uv.lock` без dev-группы, процесс от непривилегированного
  пользователя. При старте выполняет `alembic upgrade head`, затем uvicorn на порту 8000. Стартует, когда
  `db` готова; готовность `app` — `GET /api/tasks/_readiness`.

Настройки — переменные окружения; пример без секретов — `.env.example`. Проверка готовности, тесты и
остановка — README, «Запуск сервиса».

## Хранилище

Сервис хранит задания в PostgreSQL ([architecture.md](architecture.md), §2). Адрес задаёт переменная
`DATABASE_URL` в формате SQLAlchemy с асинхронным драйвером:
`postgresql+asyncpg://<пользователь>:<пароль>@<хост>:<порт>/<база>`. По умолчанию — локальная база из
`compose.yaml`: `postgresql+asyncpg://jobs:jobs@localhost:5432/jobs`.

SQLite (`sqlite+aiosqlite:///…`) остаётся только для тестов и как прежняя база прототипа, из которой
задания переносятся в PostgreSQL (раздел «Перенос данных»).

## Миграции

Схема создаётся и меняется только миграциями Alembic (`migrations/versions/`). Приложение таблицы не
создаёт. Миграции идут синхронно: `migrations/env.py` сам меняет драйвер `asyncpg` на `psycopg`, поэтому
`alembic` и приложение используют один и тот же `DATABASE_URL`.

```bash
docker compose up -d db                 # PostgreSQL на localhost:5432, данные в томе pgdata
uv run alembic upgrade head             # создать или обновить схему
uv run alembic current                  # текущая ревизия
```

## Тесты на PostgreSQL

Без переменных тесты идут на временных SQLite-базах. Если задан `TEST_DATABASE_URL`, каждый тест
получает пустую схему `public` этой базы и создаёт таблицы миграциями. Базу для тестов не смешивают с
рабочей: тесты её очищают. В CI тот же набор тестов идёт отдельным job `postgres`.

```bash
docker compose exec db createdb -U jobs jobs_test
TEST_DATABASE_URL=postgresql+asyncpg://jobs:jobs@localhost:5432/jobs_test uv run pytest --no-cov
```

## Перенос данных

Прототип хранил задания в SQLite-файле `jobs.db`. Команда `scripts/transfer_jobs.py` переносит строки
таблицы `jobs` из прежней базы в новую:

- в новой базе схема уже должна быть создана миграциями (`alembic upgrade head`);
- строка переносится целиком: статус, параметры, результат, ошибка, ключ идемпотентности, номера
  попыток и версия — задание в новой базе продолжается с того же состояния, а повтор создания с тем же
  ключом возвращает перенесённое задание;
- задания, которые уже есть в новой базе (по `id`), пропускаются — повторный запуск не создаёт
  дубликатов;
- перенос идёт одной транзакцией в новой базе: при ошибке в ней не остаётся части заданий.
  Приложение на время переноса останавливают, чтобы прежняя база не менялась.

Проверка на демонстрационном задании (тест — `src/tests/api/test_transfer.py`):

```bash
# 1. Прежняя база: SQLite-файл со схемой из миграций и тестовым заданием
DATABASE_URL=sqlite+aiosqlite:///./old.db uv run alembic upgrade head
DATABASE_URL=sqlite+aiosqlite:///./old.db uv run uvicorn app.main:app --app-dir src --port 8001
curl -s -X POST localhost:8001/api/tasks -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-1' -d '{"name":"demo","type":"asleep","params":{"seconds":1}}'
# остановить приложение (Ctrl+C), когда задание в статусе finished

# 2. Новая база: PostgreSQL, схема из миграций, перенос
docker compose up -d db
uv run alembic upgrade head
uv run python scripts/transfer_jobs.py --source sqlite+aiosqlite:///./old.db \
  --target postgresql+asyncpg://jobs:jobs@localhost:5432/jobs
# перенесено: 1, уже были: 0, всего в новой базе: 1

# 3. Задание доступно через приложение на PostgreSQL
uv run uvicorn app.main:app --app-dir src
curl -s localhost:8000/api/tasks/<id>      # тот же статус и результат, что в прежней базе
```
