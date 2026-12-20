import asyncio
import json
import logging
from typing import ClassVar, override

import pytest

from app.dispatcher import RetryAttempt
from app.domain.tool import ToolContext, ToolError
from app.logs import JsonFormatter
from tests.fakes import (
    BoomTool,
    EchoParams,
    EchoResult,
    EchoTool,
    InMemoryTasks,
    SlowTool,
    make_dispatcher,
    make_job,
)

# docs/logging.md, «События Job»
SECRET = "s3cr3t-token-in-params"


class RefusingTool(EchoTool):
    """Предусмотренный отказ: ToolError, как у fetch при ошибке единственного URL."""

    type: ClassVar[str] = "refuse"

    @override
    async def run(self, params: EchoParams, ctx: ToolContext) -> EchoResult:
        raise ToolError(
            "http_status", f"Сервер ответил 500 на {params.text}", {"status_code": 500}
        )


def field(record: logging.LogRecord, name: str) -> object:
    """Поле события, переданное через extra."""
    return record.__dict__[name]


def job_events(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if str(r.__dict__.get("event", "")).startswith("job.")
    ]


def names(records: list[logging.LogRecord]) -> list[str]:
    return [str(field(r, "event")) for r in records]


def test_7_1_successful_job_logs_started_and_finished(
    caplog: pytest.LogCaptureFixture,
) -> None:
    job = make_job("echo", {"text": SECRET})
    dispatcher = make_dispatcher(InMemoryTasks(job), EchoTool())

    with caplog.at_level(logging.INFO, logger="app.dispatcher"):
        asyncio.run(dispatcher.dispatch(str(job.id), 1))

    events = job_events(caplog)
    assert names(events) == ["job.started", "job.finished"]
    started, finished = events
    for record in events:
        assert field(record, "job_id") == str(job.id)
        assert field(record, "operation") == "echo"
        assert field(record, "attempt") == 1
    assert started.levelno == logging.INFO
    assert finished.levelno == logging.INFO
    assert field(finished, "outcome") == "finished"
    assert isinstance(field(finished, "duration_ms"), int)


def test_7_1_tool_refusal_logs_failed_with_error_code(
    caplog: pytest.LogCaptureFixture,
) -> None:
    job = make_job("refuse", {"text": SECRET})
    dispatcher = make_dispatcher(InMemoryTasks(job), RefusingTool())

    with caplog.at_level(logging.INFO, logger="app.dispatcher"):
        asyncio.run(dispatcher.dispatch(str(job.id), 1))

    events = job_events(caplog)
    assert names(events) == ["job.started", "job.failed"]
    failed = events[1]
    assert failed.levelno == logging.WARNING
    assert field(failed, "job_id") == str(job.id)
    assert field(failed, "operation") == "refuse"
    assert field(failed, "outcome") == "failed"
    assert field(failed, "error_code") == "http_status"
    # Текст ошибки и параметры задания в событие не входят.
    assert SECRET not in JsonFormatter().format(failed)


def test_7_1_unexpected_tool_error_logs_internal_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    job = make_job("boom", {"text": "x"})
    dispatcher = make_dispatcher(InMemoryTasks(job), BoomTool())

    with caplog.at_level(logging.INFO, logger="app.dispatcher"):
        asyncio.run(dispatcher.dispatch(str(job.id), 1))

    events = job_events(caplog)
    assert names(events) == ["job.started", "job.failed"]
    assert field(events[1], "error_code") == "internal_error"


def test_7_1_unknown_type_logs_failed_before_tool(
    caplog: pytest.LogCaptureFixture,
) -> None:
    job = make_job("missing", {"text": "x"})
    dispatcher = make_dispatcher(InMemoryTasks(job), EchoTool())

    with caplog.at_level(logging.INFO, logger="app.dispatcher"):
        asyncio.run(dispatcher.dispatch(str(job.id), 1))

    events = job_events(caplog)
    assert names(events) == ["job.started", "job.failed"]
    assert field(events[1], "error_code") == "unknown_type"


def test_7_1_timeout_logs_retry_then_failed_on_last_attempt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    job = make_job("slow", {"text": "x"})
    tasks = InMemoryTasks(job)
    dispatcher = make_dispatcher(tasks, SlowTool(), max_attempts=2)

    async def scenario() -> None:
        with pytest.raises(RetryAttempt):
            await dispatcher.dispatch(str(job.id), 1)
        await dispatcher.dispatch(str(job.id), 2)

    with caplog.at_level(logging.INFO, logger="app.dispatcher"):
        asyncio.run(scenario())

    events = job_events(caplog)
    assert names(events) == ["job.started", "job.retry", "job.started", "job.failed"]
    assert [field(r, "attempt") for r in events] == [1, 1, 2, 2]
    assert field(events[1], "error_code") == "timeout"
    assert field(events[3], "error_code") == "timeout"


def test_7_1_worker_lost_logs_failed_without_operation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    job = make_job("echo", {"text": "x"})
    dispatcher = make_dispatcher(InMemoryTasks(job), EchoTool(), max_attempts=1)

    with caplog.at_level(logging.INFO, logger="app.dispatcher"):
        asyncio.run(dispatcher.dispatch(str(job.id), 2))

    events = job_events(caplog)
    assert names(events) == ["job.failed"]
    assert field(events[0], "error_code") == "worker_lost"
    assert field(events[0], "operation") is None


def test_7_1_record_is_json_line_with_required_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    job = make_job("echo", {"text": "x"})
    dispatcher = make_dispatcher(InMemoryTasks(job), EchoTool())

    with caplog.at_level(logging.INFO, logger="app.dispatcher"):
        asyncio.run(dispatcher.dispatch(str(job.id), 1))

    line = JsonFormatter().format(job_events(caplog)[-1])
    assert "\n" not in line
    entry = json.loads(line)  # pyright: ignore[reportAny]
    assert isinstance(entry, dict)
    assert entry["event"] == "job.finished"
    assert entry["level"] == "INFO"
    assert entry["logger"] == "app.dispatcher"
    assert entry["job_id"] == str(job.id)
    assert entry["operation"] == "echo"
    assert entry["outcome"] == "finished"
    assert str(entry["ts"]).endswith("+00:00")
