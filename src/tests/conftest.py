from pathlib import Path

import pytest
from alembic import command

from tests.db import alembic_config


@pytest.fixture
def database_url(tmp_path: Path) -> str:
    """Пустая SQLite-база, схема которой создана миграциями."""
    url = f"sqlite+aiosqlite:///{(tmp_path / 'jobs.db').as_posix()}"
    command.upgrade(alembic_config(url), "head")
    return url
