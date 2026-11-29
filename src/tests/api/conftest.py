import asyncio
import time
from collections.abc import Callable, Iterator
from typing import Any, ClassVar, cast, override
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from app.domain.job import Job, JobStatus
from app.domain.tool import Tool, ToolContext, ToolError
from app.infrastructure.db import create_engine
from app.main import create_app
from app.registry import Registry
from app.repositories.sql import SqlUnitOfWork
from app.services.jobs import request_fingerprint
from app.settings import Settings
from app.tools.asleep import AsleepParams, AsleepResult
from tests.contract import ContractClient


class ScriptedAsleep(Tool[AsleepParams, AsleepResult]):
    """Tool типа asleep для тестов API: исход каждого запуска задаёт тест, без реального ожидания.

    ok — сразу результат; fail — ToolError; block — «работает», пока задание не отменят.
    """

    type: ClassVar[str] = "asleep"
    params_model: ClassVar[type[BaseModel]] = AsleepParams
    result_model: ClassVar[type[BaseModel]] = AsleepResult
    timeout_seconds: ClassVar[int] = 3600

    def __init__(self) -> None:
        self.outcomes: list[str] = []
        self.calls: int = 0
        self.interrupted: int = 0

    @override
    async def run(self, params: AsleepParams, ctx: ToolContext) -> AsleepResult:
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if outcome == "fail":
            raise ToolError("http_status", "Сервер ответил 500", {"status_code": 500})
        if outcome == "block":
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                self.interrupted += 1
                raise
        return AsleepResult(slept_seconds=params.seconds)


type ClientFactory = Callable[..., ContractClient]


@pytest.fixture
def make_client(database_url: str) -> Iterator[ClientFactory]:
    """Запускает приложение на тестовой базе; каждый вызов — новый «процесс» сервиса."""
    clients: list[ContractClient] = []

    def factory(registry: Registry | None = None, **kwargs: Any) -> ContractClient:  # pyright: ignore[reportExplicitAny, reportAny]
        app = create_app(Settings(database_url=database_url), registry=registry)
        client = ContractClient(app, **kwargs)  # pyright: ignore[reportAny]
        _ = client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def tool() -> ScriptedAsleep:
    return ScriptedAsleep()


@pytest.fixture
def client(make_client: ClientFactory, tool: ScriptedAsleep) -> ContractClient:
    return make_client(Registry([tool]))


def create(
    client: ContractClient,
    body: dict[str, object] | None = None,
    key: str | None = None,
) -> httpx.Response:
    return client.post(
        "/api/tasks",
        json=body or {"name": "pause", "type": "asleep", "params": {"seconds": 1}},
        headers={"Idempotency-Key": key or str(uuid4())},
    )


def wait_status(
    client: ContractClient, task_id: str, status: str, timeout: float = 5.0
) -> dict[str, Any]:  # pyright: ignore[reportExplicitAny]
    deadline = time.monotonic() + timeout
    while True:
        task: dict[str, Any] = client.get(f"/api/tasks/{task_id}").json()  # pyright: ignore[reportExplicitAny, reportAny]
        if task["status"] == status or time.monotonic() > deadline:
            assert task["status"] == status, task
            return task
        time.sleep(0.02)


ASLEEP: dict[str, object] = {
    "name": "pause",
    "type": "asleep",
    "params": {"seconds": 1},
}


def app_state(client: ContractClient) -> Any:  # pyright: ignore[reportExplicitAny]
    return cast(FastAPI, client.app).state


def error_of(response_json: dict[str, object]) -> dict[str, object]:
    error = response_json["error"]
    assert isinstance(error, dict)
    return error  # pyright: ignore[reportUnknownVariableType]


def insert_job(database_url: str, job: Job) -> None:
    """Записать задание напрямую в базу — например, чужое или оставшееся с прошлого запуска."""

    async def scenario() -> None:
        engine = create_engine(database_url)
        async with SqlUnitOfWork(engine) as uow:
            await uow.jobs.add(job, request_fingerprint(job.name, job.type, job.params))
            await uow.commit()
        await engine.dispose()

    asyncio.run(scenario())


def foreign_job(status: JobStatus = JobStatus.FINISHED) -> Job:
    return Job(
        user_id=uuid4(),
        name="чужое",
        type="asleep",
        params={"seconds": 1},
        idempotency_key="foreign",
        status=status,
    )
