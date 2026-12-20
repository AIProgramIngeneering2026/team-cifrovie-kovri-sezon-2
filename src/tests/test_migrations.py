from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from app.infrastructure.db import metadata
from tests.db import alembic_config, sync_url


def test_migrations_apply_to_empty_database(tmp_path: Path) -> None:
    path = (tmp_path / "empty.db").as_posix()
    config = alembic_config(f"sqlite+aiosqlite:///{path}")
    engine = create_engine(f"sqlite:///{path}")

    command.upgrade(config, "head")

    with engine.connect() as conn:
        tables = set(inspect(conn).get_table_names())
        assert {"jobs", "alembic_version"} <= tables
        # Схема из миграций совпадает с той, по которой пишет приложение.
        diff = compare_metadata(MigrationContext.configure(conn), metadata)
        assert diff == []
        unique = inspect(conn).get_unique_constraints("jobs")
        assert ["user_id", "idempotency_key"] in [u["column_names"] for u in unique]

    command.downgrade(config, "base")
    with engine.connect() as conn:
        assert "jobs" not in inspect(conn).get_table_names()
    engine.dispose()


def test_7_4_migrated_schema_matches_models_on_configured_database(
    database_url: str,
) -> None:
    """Та же сверка на базе из database_url — PostgreSQL, если задан TEST_DATABASE_URL."""
    engine = create_engine(sync_url(database_url))
    with engine.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), metadata) == []
    engine.dispose()
