# Интеграционные тесты API на тестовой SQLite-базе из миграций (docs/testing.md, сценарии 4, 6, 7, 9, 10).
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, override
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text

import app.domain.job as job_module
from app.main import create_app
from app.settings import Settings
from tests.api.conftest import (
    ASLEEP,
    ClientFactory,
    ScriptedAsleep,
    app_state,
    create,
    foreign_job,
    insert_job,
)
from tests.contract import ContractClient
from tests.db import alembic_config

FIXED_NOW = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)


class FrozenDatetime(datetime):
    @override
    @classmethod
    def now(cls, tz: Any = None) -> FrozenDatetime:  # pyright: ignore[reportExplicitAny, reportAny]
        return cls.fromtimestamp(FIXED_NOW.timestamp(), tz)  # pyright: ignore[reportAny]


@pytest.fixture(autouse=True)
def frozen_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Часы ядра (app.domain.job) показывают FIXED_NOW."""
    monkeypatch.setattr(job_module, "datetime", FrozenDatetime)


def count_jobs(database_url: str) -> int:
    """Число строк в таблице jobs — прямо из базы, мимо API."""
    engine = create_engine(database_url.replace("sqlite+aiosqlite", "sqlite"))
    with engine.connect() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM jobs")).scalar_one()
    engine.dispose()
    return int(count)


def drain_queue(client: ContractClient) -> None:
    """Дождаться, пока воркер в процессе обработает все сообщения, — без sleep и опроса."""
    client.portal.call(app_state(client).queue.join)  # pyright: ignore[reportOptionalMemberAccess, reportAny]


def hold_queue(client: ContractClient, monkeypatch: pytest.MonkeyPatch) -> list[UUID]:
    """Очередь принимает сообщения, но не выполняет их: задание остаётся в created."""
    enqueued: list[UUID] = []

    async def record(job_id: UUID, attempt: int = 1, delay: float = 0.0) -> None:
        enqueued.append(job_id)

    monkeypatch.setattr(app_state(client).queue, "enqueue", record)
    return enqueued


def assert_error_format(response: httpx.Response, status: int, code: str) -> None:
    """Единый формат ошибки: только error{code, message, details}, JSON, X-Request-ID."""
    assert response.status_code == status
    assert response.headers["Content-Type"].startswith("application/json")
    assert response.headers["X-Request-ID"]
    body: dict[str, Any] = response.json()  # pyright: ignore[reportExplicitAny, reportAny]
    assert set(body) == {"error"}
    error: dict[str, Any] = body["error"]  # pyright: ignore[reportExplicitAny, reportAny]
    assert set(error) == {"code", "message", "details"}
    assert error["code"] == code
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["details"], dict)
    for leak in ("Traceback", "SELECT", ".py"):
        assert leak not in response.text


# --- Обычный путь ---------------------------------------------------------------


def test_task_lifecycle_when_created_via_api_returns_state_and_result(
    make_client: ClientFactory, database_url: str
) -> None:
    client = make_client()  # настоящий AsleepTool из Registry по умолчанию

    created = create(client, ASLEEP, key="normal-path")
    drain_queue(client)
    state = client.get(f"/api/tasks/{created.json()['id']}")

    assert created.status_code == 201
    assert created.json()["status"] == "created"
    assert created.json()["created_at"] == "2026-12-06T10:00:00Z"
    assert created.headers["Location"] == f"/api/tasks/{created.json()['id']}"
    assert state.status_code == 200
    task = state.json()
    assert task["id"] == created.json()["id"]
    assert task["status"] == "finished"
    assert task["result"] == {"slept_seconds": 1}
    assert task["error"] is None
    assert task["started_at"] == task["finished_at"] == "2026-12-06T10:00:00Z"
    assert count_jobs(database_url) == 1


def test_task_list_when_task_finished_shows_same_state_as_get(
    client: ContractClient,
) -> None:
    task_id = create(client, ASLEEP).json()["id"]
    drain_queue(client)

    page = client.get("/api/tasks").json()
    single = client.get(f"/api/tasks/{task_id}").json()

    assert page["total"] == 1
    assert page["items"] == [single]


# --- Миграции -------------------------------------------------------------------


def test_migrations_when_downgraded_and_upgraded_again_api_creates_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'roundtrip.db').as_posix()}"
    config = alembic_config(url)
    command.upgrade(config, "head")
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    with ContractClient(create_app(Settings(database_url=url))) as client:
        _ = hold_queue(client, monkeypatch)

        response = create(client, ASLEEP, key="after-roundtrip")

        assert response.status_code == 201
    sync = create_engine(url.replace("sqlite+aiosqlite", "sqlite"))
    with sync.connect() as conn:
        assert {"jobs", "alembic_version"} <= set(inspect(conn).get_table_names())
    sync.dispose()
    assert count_jobs(url) == 1


def test_api_when_database_created_by_migrations_persists_task(
    client: ContractClient, database_url: str
) -> None:
    jobs_before = count_jobs(database_url)

    task_id = create(client, ASLEEP, key="db-check").json()["id"]

    engine = create_engine(database_url.replace("sqlite+aiosqlite", "sqlite"))
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT name, type, idempotency_key FROM jobs WHERE id = :id"),
            {"id": UUID(task_id).hex},
        ).one()
    engine.dispose()
    assert jobs_before == 0
    assert (row.name, row.type, row.idempotency_key) == ("pause", "asleep", "db-check")


# --- Идемпотентность (критический сценарий 6) -----------------------------------


def test_create_when_same_key_and_same_body_returns_previous_response_without_new_job(
    client: ContractClient, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    enqueued = hold_queue(client, monkeypatch)
    first = create(client, ASLEEP, key="double-click")

    second = create(client, ASLEEP, key="double-click")

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json() == first.json()
    assert count_jobs(database_url) == 1
    assert enqueued == [UUID(first.json()["id"])]  # в очередь поставлено один раз


def test_create_when_same_key_and_same_body_after_finish_returns_same_job_and_runs_once(
    client: ContractClient, tool: ScriptedAsleep, database_url: str
) -> None:
    first = create(client, ASLEEP, key="late-repeat")
    drain_queue(client)

    second = create(client, ASLEEP, key="late-repeat")
    drain_queue(client)

    assert second.status_code == 200
    assert second.json() == client.get(f"/api/tasks/{first.json()['id']}").json()
    assert second.json()["status"] == "finished"
    assert count_jobs(database_url) == 1
    assert tool.calls == 1


@pytest.mark.parametrize(
    "other_body",
    [
        {**ASLEEP, "params": {"seconds": 2}},
        {**ASLEEP, "name": "другое имя"},
    ],
    ids=["other-params", "other-name"],
)
def test_create_when_same_key_and_other_body_returns_422_mismatch_and_keeps_job(
    client: ContractClient,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    other_body: dict[str, object],
) -> None:
    _ = hold_queue(client, monkeypatch)
    first = create(client, ASLEEP, key="reused")

    response = create(client, other_body, key="reused")

    assert_error_format(response, 422, "idempotency_key_mismatch")
    assert response.json()["error"]["details"] == {"idempotency_key": "reused"}
    assert count_jobs(database_url) == 1
    assert client.get(f"/api/tasks/{first.json()['id']}").json() == first.json()


def test_create_when_same_key_used_by_other_user_creates_own_job(
    client: ContractClient, database_url: str
) -> None:
    insert_job(database_url, foreign_job())  # ключ "foreign" у другого пользователя

    response = create(client, ASLEEP, key="foreign")

    assert response.status_code == 201
    assert count_jobs(database_url) == 2


# --- Единый формат ошибок (критический сценарий 7) -------------------------------

type Prepared = tuple[str, str, dict[str, Any]]  # pyright: ignore[reportExplicitAny]


@dataclass(frozen=True)
class ErrorCase:
    arrange: Callable[[ContractClient, pytest.MonkeyPatch], Prepared]
    status: int
    code: str
    jobs_after: int


def _post(body: dict[str, object], key: str | None = "k") -> Prepared:
    headers = {"Idempotency-Key": key} if key else {}
    return "POST", "/api/tasks", {"json": body, "headers": headers}


def _invalid_params(_c: ContractClient, _m: pytest.MonkeyPatch) -> Prepared:
    return _post({**ASLEEP, "params": {"seconds": 0}})


def _unknown_type(_c: ContractClient, _m: pytest.MonkeyPatch) -> Prepared:
    return _post({"name": "x", "type": "resize_image", "params": {}})


def _missing_key(_c: ContractClient, _m: pytest.MonkeyPatch) -> Prepared:
    return _post(ASLEEP, key=None)


def _missing_task(_c: ContractClient, _m: pytest.MonkeyPatch) -> Prepared:
    return "GET", f"/api/tasks/{uuid4()}", {}


def _cancel_finished(client: ContractClient, _m: pytest.MonkeyPatch) -> Prepared:
    task_id = create(client, ASLEEP).json()["id"]
    drain_queue(client)
    return "POST", f"/api/tasks/{task_id}/cancel", {}


def _delete_created(
    client: ContractClient, monkeypatch: pytest.MonkeyPatch
) -> Prepared:
    _ = hold_queue(client, monkeypatch)
    task_id = create(client, ASLEEP).json()["id"]
    return "DELETE", f"/api/tasks/{task_id}", {}


def _key_of_deleted(client: ContractClient, _m: pytest.MonkeyPatch) -> Prepared:
    task_id = create(client, ASLEEP, key="old").json()["id"]
    drain_queue(client)
    _ = client.delete(f"/api/tasks/{task_id}")
    return _post(ASLEEP, key="old")


def _key_mismatch(client: ContractClient, _m: pytest.MonkeyPatch) -> Prepared:
    _ = create(client, ASLEEP, key="k")
    return _post({**ASLEEP, "params": {"seconds": 5}}, key="k")


def _queue_down(client: ContractClient, monkeypatch: pytest.MonkeyPatch) -> Prepared:
    async def broken(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("redis://secret-host:6379 недоступен")

    monkeypatch.setattr(app_state(client).queue, "enqueue", broken)
    return _post(ASLEEP)


ERROR_CASES: dict[str, ErrorCase] = {
    "invalid-params": ErrorCase(_invalid_params, 422, "validation_error", 0),
    "unknown-type": ErrorCase(_unknown_type, 422, "validation_error", 0),
    "missing-idempotency-key": ErrorCase(_missing_key, 422, "validation_error", 0),
    "missing-task": ErrorCase(_missing_task, 404, "not_found", 0),
    "cancel-finished": ErrorCase(_cancel_finished, 409, "invalid_transition", 1),
    "delete-created": ErrorCase(_delete_created, 409, "task_active", 1),
    "key-of-deleted-task": ErrorCase(_key_of_deleted, 409, "idempotency_key_used", 1),
    "key-with-other-body": ErrorCase(_key_mismatch, 422, "idempotency_key_mismatch", 1),
    "queue-unavailable": ErrorCase(_queue_down, 503, "service_unavailable", 0),
}


@pytest.mark.parametrize("case", ERROR_CASES.values(), ids=ERROR_CASES.keys())
def test_error_when_request_fails_returns_unified_body_and_status(
    client: ContractClient,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    case: ErrorCase,
) -> None:
    method, path, kwargs = case.arrange(client, monkeypatch)

    response = client.request(method, path, **kwargs)

    assert_error_format(response, case.status, case.code)
    assert count_jobs(database_url) == case.jobs_after


def test_error_when_validation_fails_lists_field_in_details(
    client: ContractClient, tool: ScriptedAsleep
) -> None:
    response = create(client, {**ASLEEP, "params": {"seconds": "много"}})

    assert_error_format(response, 422, "validation_error")
    fields = response.json()["error"]["details"]["fields"]
    assert [(f["field"], f["location"]) for f in fields] == [("params.seconds", "body")]
    assert tool.calls == 0
