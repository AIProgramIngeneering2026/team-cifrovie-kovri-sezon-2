import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import ClassVar, override

import pytest

from app.dispatcher import JobToRun
from app.domain.job import Job, JobStatus
from app.domain.tool import ToolContext, ToolError
from app.tools.asleep import AsleepTool
from tests.fakes import (
    BoomTool,
    EchoParams,
    EchoResult,
    EchoTool,
    FakeHttp,
    InMemoryTasks,
    make_dispatcher,
    make_job,
)

S = JobStatus
T0 = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class SpyTasks(InMemoryTasks):
    """InMemoryTasks, который запоминает обращения Dispatcher к TaskService."""

    def __init__(self, *jobs: Job) -> None:
        super().__init__(*jobs)
        self.leases: list[timedelta] = []
        self.finished: list[tuple[str, int]] = []
        self.failed: list[tuple[str, int | None]] = []

    @override
    async def start(
        self, job_id: str, attempt: int, lease: timedelta
    ) -> JobToRun | None:
        self.leases.append(lease)
        return await super().start(job_id, attempt, lease)

    @override
    async def finish(self, job_id: str, result: object, attempt: int) -> None:
        self.finished.append((job_id, attempt))
        await super().finish(job_id, result, attempt)

    @override
    async def fail(
        self, job_id: str, error: Mapping[str, object], attempt: int | None
    ) -> None:
        self.failed.append((job_id, attempt))
        await super().fail(job_id, error, attempt)


class ContextSpyTool(EchoTool):
    """Запоминает ToolContext, который передал Dispatcher."""

    def __init__(self) -> None:
        super().__init__()
        self.contexts: list[ToolContext] = []

    @override
    async def run(self, params: EchoParams, ctx: ToolContext) -> EchoResult:
        self.contexts.append(ctx)
        return await super().run(params, ctx)


class LongTool(EchoTool):
    type: ClassVar[str] = "long"
    timeout_seconds: ClassVar[int] = 120


def test_s1_2_dispatch_created_job_goes_through_running_to_finished() -> None:
    async def scenario() -> None:
        job = make_job("asleep", {"seconds": 1})
        tasks = InMemoryTasks(job)
        dispatcher = make_dispatcher(tasks, AsleepTool())
        status_before = job.status

        await dispatcher.dispatch(str(job.id), 1)

        assert status_before == S.CREATED
        assert job.status == S.FINISHED
        assert job.result == {"slept_seconds": 1}
        assert job.error is None
        assert job.started_at is not None and job.finished_at is not None
        assert job.started_at <= job.finished_at

    asyncio.run(scenario())


def test_dispatch_tool_success_saves_result_and_keeps_params() -> None:
    async def scenario() -> None:
        job = make_job(params={"text": "hi"})
        tool = EchoTool()
        tasks = SpyTasks(job)

        await make_dispatcher(tasks, tool).dispatch(str(job.id), 1)

        assert (job.status, job.result, tool.calls) == (S.FINISHED, {"text": "hi"}, 1)
        assert job.params == {"text": "hi"}  # параметры задания не изменились
        assert tasks.finished == [(str(job.id), 1)]
        assert tasks.failed == []

    asyncio.run(scenario())


def test_dispatch_tool_run_receives_job_id_attempt_and_http_adapter() -> None:
    async def scenario() -> None:
        job = make_job()
        tool = ContextSpyTool()
        http = FakeHttp({})

        await make_dispatcher(InMemoryTasks(job), tool, http=http).dispatch(
            str(job.id), 1
        )

        [ctx] = tool.contexts
        assert (ctx.job_id, ctx.attempt, ctx.http) == (str(job.id), 1, http)

    asyncio.run(scenario())


def test_dispatch_attempt_lease_is_longest_tool_timeout() -> None:
    async def scenario() -> None:
        job = make_job()
        tasks = SpyTasks(job)

        await make_dispatcher(tasks, EchoTool(), LongTool()).dispatch(str(job.id), 1)

        assert tasks.leases == [timedelta(seconds=120)]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("params", "fields"),
    [
        ({}, ["text"]),
        ({"text": 5}, ["text"]),
        ({"text": None}, ["text"]),
        ({"text": "hi", "extra": True}, ["extra"]),
        ({"text": 5, "extra": True}, ["text", "extra"]),
    ],
    ids=["missing", "wrong_type", "null", "unknown_field", "two_fields"],
)
def test_e2_dispatch_invalid_params_fails_job_with_fields_and_tool_not_called(
    params: dict[str, object], fields: list[str]
) -> None:
    async def scenario() -> None:
        job = make_job(params=params)
        tool = EchoTool()

        await make_dispatcher(InMemoryTasks(job), tool).dispatch(str(job.id), 1)

        assert (job.status, tool.calls) == (S.FAILED, 0)
        assert job.error is not None
        assert job.error["code"] == "invalid_params"
        assert job.error["details"] == {"fields": fields}
        assert job.result is None

    asyncio.run(scenario())


def test_dispatch_unknown_operation_fails_job_with_unknown_type_and_no_tool_runs() -> (
    None
):
    async def scenario() -> None:
        job = make_job("resize")
        tool = EchoTool()
        tasks = SpyTasks(job)

        await make_dispatcher(tasks, tool).dispatch(str(job.id), 1)

        assert (job.status, tool.calls) == (S.FAILED, 0)
        assert job.error is not None
        assert job.error["code"] == "unknown_type"
        assert job.error["details"] == {"type": "resize"}
        assert tasks.failed == [(str(job.id), 1)]

    asyncio.run(scenario())


def test_dispatch_tool_crash_fails_job_without_leaking_details() -> None:
    async def scenario() -> None:
        job = make_job("boom")
        tool = BoomTool()

        await make_dispatcher(InMemoryTasks(job), tool).dispatch(str(job.id), 1)

        assert (job.status, tool.calls) == (S.FAILED, 1)
        assert job.error == {
            "code": "internal_error",
            "message": "Внутренняя ошибка исполнителя",
            "details": {},
        }
        assert "ошибка в коде Tool" not in str(job.error)

    asyncio.run(scenario())


def test_dispatch_tool_refusal_saves_tool_error_as_is() -> None:
    class RefusingTool(EchoTool):
        @override
        async def run(self, params: EchoParams, ctx: ToolContext) -> EchoResult:
            raise ToolError("too_large", "Файл больше лимита", {"max_bytes": 10})

    async def scenario() -> None:
        job = make_job()

        await make_dispatcher(InMemoryTasks(job), RefusingTool()).dispatch(
            str(job.id), 1
        )

        assert job.status == S.FAILED
        assert job.error == {
            "code": "too_large",
            "message": "Файл больше лимита",
            "details": {"max_bytes": 10},
        }

    asyncio.run(scenario())


def test_dispatch_cancelled_job_does_not_run_tool_and_keeps_status() -> None:
    async def scenario() -> None:
        job = make_job()
        job.cancel(T0)
        tool = EchoTool()
        tasks = InMemoryTasks(job)

        await make_dispatcher(tasks, tool).dispatch(str(job.id), 1)

        assert (job.status, tool.calls, job.result) == (S.CANCELLED, 0, None)
        assert tasks.rejected == ["run from cancelled"]

    asyncio.run(scenario())


def test_dispatch_unknown_job_id_does_nothing() -> None:
    async def scenario() -> None:
        tool = EchoTool()
        tasks = SpyTasks()

        await make_dispatcher(tasks, tool).dispatch("missing", 1)

        assert (tool.calls, tasks.finished, tasks.failed) == (0, [], [])

    asyncio.run(scenario())


def test_tool_error_without_details_serializes_empty_details() -> None:
    error = ToolError("network_error", "Сеть недоступна")

    as_dict = error.to_dict()

    assert as_dict == {
        "code": "network_error",
        "message": "Сеть недоступна",
        "details": {},
    }


def test_tool_timeout_for_by_default_equals_timeout_seconds() -> None:
    tool = EchoTool()

    timeout = tool.timeout_for(EchoParams(text="hi"))

    assert timeout == EchoTool.timeout_seconds
