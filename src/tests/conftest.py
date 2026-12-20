import os
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, text

from tests.db import alembic_config, sync_url

# Адрес пустой базы PostgreSQL для тестов (CI, docs/operations.md). Не задан — тесты идут на SQLite.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
def database_url(tmp_path: Path) -> str:
    """Пустая база, схема которой создана миграциями: PostgreSQL из TEST_DATABASE_URL или SQLite-файл."""
    if TEST_DATABASE_URL:
        reset_postgres(TEST_DATABASE_URL)
        url = TEST_DATABASE_URL
    else:
        url = f"sqlite+aiosqlite:///{(tmp_path / 'jobs.db').as_posix()}"
    command.upgrade(alembic_config(url), "head")
    return url


def reset_postgres(url: str) -> None:
    """У каждого теста своя БД (docs/testing.md): схему public пересоздаём перед тестом."""
    engine = create_engine(sync_url(url))
    with engine.begin() as conn:
        _ = conn.execute(text("DROP SCHEMA public CASCADE"))
        _ = conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
