"""Отказ внешнего сервиса и его след в журнале (практика 7.6).

Сценарий: задание fetch обращается к fake-сервису, который отвечает 503. Тест проверяет цепочку
событий журнала, связь записей через correlation ID и отсутствие секрета в журнале. Исход
внешнего вызова виден только в результате задания (API), в журнале его нет — это зафиксировано
как факт для разбора в docs/failure-analysis.md.
"""

import json
import logging
import traceback
from collections.abc import Iterator

import pytest

from app.infrastructure.http import HttpxAdapter
from app.logs import JsonFormatter
from app.main import create_app
from app.registry import Registry
from app.settings import Settings
from app.tools.fetch import FetchTool
from tests.api.conftest import create, wait_status
from tests.contract import ContractClient
from tests.external.fake_service import FakeService

pytestmark = pytest.mark.integration

SECRET = "artificial-secret-7f3a9c"
STATUS_REQUEST_ID = "status-check-1"


def field(record: logging.LogRecord, name: str) -> object:
    return record.__dict__.get(name)


def dump(record: logging.LogRecord) -> str:
    """Всё, что запись может вывести в журнал: поля, текст и трасса исключения."""
    text = json.dumps(record.__dict__, ensure_ascii=False, default=str)
    text += record.getMessage()
    if record.exc_info:
        text += "".join(traceback.format_exception(*record.exc_info))
    return text


@pytest.fixture
def client(database_url: str) -> Iterator[ContractClient]:
    """Приложение с настоящим FetchTool и HTTP-адаптером без повторов (отказ не повторяется)."""
    app = create_app(
        Settings(database_url=database_url),
        registry=Registry([FetchTool()]),
        http=HttpxAdapter(retries=0),
    )
    with ContractClient(app) as test_client:
        yield test_client


def test_7_6_external_failure_chain_in_log(
    client: ContractClient,
    fake_service: FakeService,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Секрет в строке запроса внешнего адреса: в журнал он попадать не должен.
    url = f"{fake_service.base_url}/unavailable?token={SECRET}"

    with caplog.at_level(logging.DEBUG):
        created = create(
            client, {"name": "отчёт", "type": "fetch", "params": {"urls": [url]}}
        )
        task_id = str(created.json()["id"])
        task = wait_status(client, task_id, "finished")
        _ = client.get(
            f"/api/tasks/{task_id}", headers={"X-Request-ID": STATUS_REQUEST_ID}
        )

    create_id = created.headers["X-Request-ID"]

    # Исход Job и внешнего вызова виден в результате задания (API), а не в журнале.
    assert task["status"] == "finished"
    item = task["result"][0]
    assert item["ok"] is False
    assert item["status_code"] == 503
    assert item["error"]["code"] == "http_status"
    # Внешний сервис получил ровно один запрос: повторов не было.
    assert fake_service.requests == ["/unavailable"]

    # События попытки: ровно «началась» и «завершилась»; кода ошибки внешнего вызова в них нет.
    job_events = [
        r
        for r in caplog.records
        if field(r, "job_id") == task_id and str(field(r, "event")).startswith("job.")
    ]
    assert [field(r, "event") for r in job_events] == ["job.started", "job.finished"]
    finished = job_events[1]
    assert field(finished, "outcome") == "finished"
    assert "error_code" not in finished.__dict__

    # Записи фонового выполнения этой Job несут ID запроса создания.
    background = [
        r
        for r in caplog.records
        if field(r, "job_id") == task_id and field(r, "event") != "http.request"
    ]
    assert background
    assert {field(r, "request_id") for r in background} == {create_id}

    # Запрос состояния различим: свой ID, тот же job_id.
    http_records = {
        str(field(r, "request_id")): r
        for r in caplog.records
        if field(r, "event") == "http.request"
    }
    assert create_id != STATUS_REQUEST_ID
    assert field(http_records[create_id], "job_id") == task_id
    assert field(http_records[STATUS_REQUEST_ID], "job_id") == task_id

    # Секрет из адреса не попал ни в одну запись (поля, текст, трасса).
    assert [dump(r) for r in caplog.records if SECRET in dump(r)] == []

    # Безопасный фрагмент для docs/failure-analysis.md: запуск с флагом -s выводит эти строки.
    fragment = [
        r
        for r in caplog.records
        if field(r, "request_id") in {create_id, STATUS_REQUEST_ID}
        and field(r, "event") in {"http.request", "job.started", "job.finished"}
    ]
    formatter = JsonFormatter()
    for record in fragment:
        print(formatter.format(record))
