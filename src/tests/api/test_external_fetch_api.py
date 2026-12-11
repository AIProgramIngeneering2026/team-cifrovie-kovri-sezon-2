# Практика 6, пункт 6.1: fetch через API идёт в сеть через HttpxAdapter приложения (как в
# рабочей сборке); внешний сервис подменён локальным fake — его адрес передаётся в urls.
import pytest

from app.registry import Registry
from app.tools.fetch import FetchTool
from tests.api.conftest import ClientFactory, create
from tests.api.test_integration_api import drain_queue
from tests.external.fake_service import run_fake_service

pytestmark = pytest.mark.integration


def test_6_1_fetch_via_api_calls_external_service_through_adapter_and_saves_result(
    make_client: ClientFactory,
) -> None:
    with run_fake_service() as fake:
        client = make_client(Registry([FetchTool()]))
        created = create(
            client,
            {
                "name": "ok",
                "type": "fetch",
                "params": {"urls": [f"{fake.base_url}/ok"]},
            },
        )
        drain_queue(client)
        task = client.get(f"/api/tasks/{created.json()['id']}").json()

    assert fake.requests == ["/ok"]  # запрос дошёл до подменённого адреса
    assert task["status"] == "finished"
    assert task["error"] is None
    assert task["result"] == [
        {
            "url": f"{fake.base_url}/ok",
            "ok": True,
            "status_code": 200,
            "content_type": "application/json",
            "body": {"value": 1, "report": "ok"},
            "error": None,
        }
    ]
