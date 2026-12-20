import asyncio
from pathlib import Path

from alembic import command

from app.infrastructure.transfer import transfer_jobs
from app.main import create_app
from app.registry import Registry
from app.settings import Settings
from tests.api.conftest import (
    ASLEEP,
    ClientFactory,
    ScriptedAsleep,
    create,
    wait_status,
)
from tests.contract import ContractClient
from tests.db import alembic_config

# docs/operations.md, «Перенос данных»: прежняя база — SQLite-файл, новая — database_url
# (PostgreSQL, если задан TEST_DATABASE_URL).


def old_database(tmp_path: Path) -> str:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'old.db').as_posix()}"
    command.upgrade(alembic_config(url), "head")
    return url


def test_7_4_jobs_from_old_database_are_available_in_new_one(
    tmp_path: Path, database_url: str, make_client: ClientFactory
) -> None:
    source_url = old_database(tmp_path)
    tool = ScriptedAsleep()
    tool.outcomes = ["ok", "fail"]
    with ContractClient(
        create_app(Settings(database_url=source_url), registry=Registry([tool]))
    ) as old:
        done = create(old, ASLEEP, key="old-done").json()
        _ = wait_status(old, str(done["id"]), "finished")
        failed = create(old, ASLEEP, key="old-failed").json()
        _ = wait_status(old, str(failed["id"]), "failed")
        before = {
            str(t["id"]): old.get(f"/api/tasks/{t['id']}").json()
            for t in (done, failed)
        }

    report = asyncio.run(transfer_jobs(source_url, database_url))

    assert (report.copied, report.skipped, report.total_in_target) == (2, 0, 2)
    new = make_client(Registry([ScriptedAsleep()]))
    for task_id, task in before.items():
        assert new.get(f"/api/tasks/{task_id}").json() == task
    assert new.get("/api/tasks").json()["total"] == 2
    # Ключ идемпотентности перенесён: повтор создания возвращает прежнее задание.
    again = create(new, ASLEEP, key="old-done")
    assert again.status_code == 200
    assert again.json()["id"] == done["id"]


def test_7_4_repeated_transfer_does_not_duplicate_jobs(
    tmp_path: Path, database_url: str
) -> None:
    source_url = old_database(tmp_path)
    with ContractClient(
        create_app(
            Settings(database_url=source_url), registry=Registry([ScriptedAsleep()])
        )
    ) as old:
        task = create(old, ASLEEP).json()
        _ = wait_status(old, str(task["id"]), "finished")

    first = asyncio.run(transfer_jobs(source_url, database_url))
    second = asyncio.run(transfer_jobs(source_url, database_url))

    assert (first.copied, first.skipped) == (1, 0)
    assert (second.copied, second.skipped, second.total_in_target) == (0, 1, 1)
