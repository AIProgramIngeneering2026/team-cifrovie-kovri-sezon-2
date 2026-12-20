import json
import logging
import traceback
from typing import override

import pytest

from app.domain.tool import ToolContext
from app.registry import Registry
from app.tools.asleep import AsleepParams, AsleepResult
from tests.api.conftest import ClientFactory, ScriptedAsleep, create, wait_status

# docs/api/openapi.yaml, раздел «Correlation ID»
SECRET = "artificial-secret-7f3a9c"
tool_logger = logging.getLogger("tests.tool")


class LoggingAsleep(ScriptedAsleep):
    """Tool, который сам пишет в журнал во время фонового выполнения."""

    @override
    async def run(self, params: AsleepParams, ctx: ToolContext) -> AsleepResult:
        tool_logger.info(
            "Tool выполняется", extra={"event": "tool.run", "job_id": ctx.job_id}
        )
        return await super().run(params, ctx)


def field(record: logging.LogRecord, name: str) -> object:
    return record.__dict__.get(name)


def http_requests(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if field(r, "event") == "http.request"]


def dump(record: logging.LogRecord) -> str:
    """Всё, что запись может вывести в журнал: поля, текст и трасса исключения."""
    text = json.dumps(record.__dict__, ensure_ascii=False, default=str)
    text += record.getMessage()
    if record.exc_info:
        text += "".join(traceback.format_exception(*record.exc_info))
    return text


def test_7_2_each_request_gets_own_correlation_id(
    make_client: ClientFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client = make_client(Registry([ScriptedAsleep()]))

    with caplog.at_level(logging.INFO):
        first = client.get("/api/tasks")
        second = client.get("/api/tasks")

    ids = [first.headers["X-Request-ID"], second.headers["X-Request-ID"]]
    assert ids[0] != ids[1]
    logged = [field(r, "request_id") for r in http_requests(caplog)]
    assert logged == ids
    record = http_requests(caplog)[0]
    assert field(record, "method") == "GET"
    assert field(record, "path") == "/api/tasks"
    assert field(record, "status") == 200


def test_7_2_background_records_carry_create_request_id_and_job_id(
    make_client: ClientFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client = make_client(Registry([LoggingAsleep()]))

    with caplog.at_level(logging.INFO):
        response = create(client)
        task_id = str(response.json()["id"])
        _ = wait_status(client, task_id, "finished")

    create_id = response.headers["X-Request-ID"]
    created = [r for r in http_requests(caplog) if field(r, "status") == 201]
    assert [field(r, "request_id") for r in created] == [create_id]
    assert field(created[0], "job_id") == task_id

    tool_runs = [r for r in caplog.records if field(r, "event") == "tool.run"]
    assert len(tool_runs) == 1
    # Все записи фонового выполнения этой Job (в том числе события Dispatcher) — с ID запроса создания.
    background = [
        r
        for r in caplog.records
        if field(r, "job_id") == task_id and field(r, "event") != "http.request"
    ]
    assert background
    assert {field(r, "request_id") for r in background} == {create_id}


def test_7_2_status_request_has_own_id_and_same_job_id(
    make_client: ClientFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client = make_client(Registry([ScriptedAsleep()]))

    with caplog.at_level(logging.INFO):
        response = create(client)
        task_id = str(response.json()["id"])
        status = client.get(
            f"/api/tasks/{task_id}", headers={"X-Request-ID": "status-check-1"}
        )

    assert status.headers["X-Request-ID"] == "status-check-1"
    by_request = {str(field(r, "request_id")): r for r in http_requests(caplog)}
    create_record = by_request[response.headers["X-Request-ID"]]
    status_record = by_request["status-check-1"]
    assert field(create_record, "job_id") == field(status_record, "job_id") == task_id
    assert field(status_record, "path") == f"/api/tasks/{task_id}"


def test_7_2_artificial_secret_never_reaches_log(
    make_client: ClientFactory, caplog: pytest.LogCaptureFixture
) -> None:
    tool = ScriptedAsleep()
    tool.outcomes = ["fail"]
    client = make_client(Registry([tool]))
    auth = {"Authorization": f"Bearer {SECRET}", "Cookie": f"session={SECRET}"}

    with caplog.at_level(logging.DEBUG):
        response = client.post(
            "/api/tasks",
            json={
                "name": f"report {SECRET}",
                "type": "asleep",
                "params": {"seconds": 1},
            },
            headers={"Idempotency-Key": "secret-test", **auth},
        )
        task_id = str(response.json()["id"])
        _ = wait_status(client, task_id, "failed")
        _ = client.get(f"/api/tasks/{task_id}?token={SECRET}", headers=auth)
        invalid = client.post(
            "/api/tasks",
            json={"name": "x", "type": "asleep", "params": {"seconds": SECRET}},
            headers={"Idempotency-Key": "secret-test-2", **auth},
        )

    assert response.status_code == 201
    assert invalid.status_code == 422
    assert len(http_requests(caplog)) >= 3
    leaked = [dump(r) for r in caplog.records if SECRET in dump(r)]
    assert leaked == []
