from uuid import uuid4

import pytest

from tests.api.conftest import (
    ASLEEP,
    ClientFactory,
    ScriptedAsleep,
    app_state,
    create,
    error_of,
    foreign_job,
    insert_job,
    wait_status,
)
from tests.contract import ContractClient


def test_s1_4_same_key_other_body_is_rejected(client: ContractClient) -> None:
    first = create(client, ASLEEP, key="reused")
    other = {**ASLEEP, "params": {"seconds": 2}}

    response = create(client, other, key="reused")

    assert response.status_code == 422
    assert error_of(response.json()) == {
        "code": "idempotency_key_mismatch",
        "message": error_of(response.json())["message"],
        "details": {"idempotency_key": "reused"},
    }
    tasks = client.get("/api/tasks").json()
    assert tasks["total"] == 1
    assert tasks["items"][0]["id"] == first.json()["id"]


def test_s1_5_queue_unavailable_returns_503_and_retry_with_same_key_creates(
    client: ContractClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = app_state(client).queue
    original = queue.enqueue

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("redis://secret-host:6379 недоступен")

    monkeypatch.setattr(queue, "enqueue", broken)
    response = create(client, ASLEEP, key="after-outage")

    assert response.status_code == 503
    assert response.headers["Retry-After"]
    assert error_of(response.json())["code"] == "service_unavailable"
    assert "secret-host" not in response.text
    assert client.get("/api/tasks").json()["total"] == 0

    monkeypatch.setattr(queue, "enqueue", original)
    assert create(client, ASLEEP, key="after-outage").status_code == 201


def test_s2_2_unknown_task_is_404(client: ContractClient) -> None:
    task_id = str(uuid4())

    response = client.get(f"/api/tasks/{task_id}")

    assert response.status_code == 404
    assert error_of(response.json()) == {
        "code": "not_found",
        "message": "Задание не найдено",
        "details": {"task_id": task_id},
    }


def test_s2_2_foreign_task_is_indistinguishable_from_missing(
    client: ContractClient, database_url: str
) -> None:
    job = foreign_job()
    insert_job(database_url, job)

    for method, path in [
        ("GET", f"/api/tasks/{job.id}"),
        ("POST", f"/api/tasks/{job.id}/cancel"),
        ("POST", f"/api/tasks/{job.id}/retry"),
        ("DELETE", f"/api/tasks/{job.id}"),
    ]:
        response = client.request(method, path)
        assert response.status_code == 404, (method, path)
        assert "чужое" not in response.text


def test_s2_4_limit_above_maximum_is_rejected(client: ContractClient) -> None:
    response = client.get("/api/tasks", params={"limit": 1000})

    assert response.status_code == 422
    fields = error_of(response.json())["details"]
    assert fields == {
        "fields": [
            {
                "field": "limit",
                "location": "query",
                "code": "greater_than_maximum",
                "message": "Значение должно быть не больше 100",
            }
        ]
    }


def test_s4_3_cancel_finished_is_409_and_status_unchanged(
    client: ContractClient,
) -> None:
    task_id = create(client, ASLEEP).json()["id"]
    wait_status(client, task_id, "finished")

    response = client.post(f"/api/tasks/{task_id}/cancel")

    assert response.status_code == 409
    assert error_of(response.json())["details"] == {
        "task_id": task_id,
        "status": "finished",
        "action": "cancel",
    }
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "finished"


def test_s6_2_retry_finished_is_409(client: ContractClient) -> None:
    task_id = create(client, ASLEEP).json()["id"]
    wait_status(client, task_id, "finished")

    response = client.post(f"/api/tasks/{task_id}/retry")

    assert response.status_code == 409
    assert error_of(response.json())["code"] == "invalid_transition"


def test_s7_1_delete_finished_hides_task(client: ContractClient) -> None:
    task_id = create(client, ASLEEP).json()["id"]
    wait_status(client, task_id, "finished")

    response = client.delete(f"/api/tasks/{task_id}")

    assert response.status_code == 204
    assert client.get(f"/api/tasks/{task_id}").status_code == 404
    assert client.get("/api/tasks").json()["total"] == 0
    assert client.delete(f"/api/tasks/{task_id}").status_code == 404


def test_s7_2_delete_running_is_409_and_task_keeps_running(
    client: ContractClient, tool: ScriptedAsleep
) -> None:
    tool.outcomes = ["block"]
    task_id = create(client, ASLEEP).json()["id"]
    wait_status(client, task_id, "running")

    response = client.delete(f"/api/tasks/{task_id}")

    assert response.status_code == 409
    assert error_of(response.json())["details"] == {
        "task_id": task_id,
        "status": "running",
    }
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "running"


def test_s7_4_key_of_deleted_task_stays_used(client: ContractClient) -> None:
    task_id = create(client, ASLEEP, key="old").json()["id"]
    wait_status(client, task_id, "finished")
    assert client.delete(f"/api/tasks/{task_id}").status_code == 204

    response = create(client, ASLEEP, key="old")

    assert response.status_code == 409
    assert error_of(response.json())["code"] == "idempotency_key_used"
    assert client.get("/api/tasks").json()["total"] == 0


def test_e2_1_non_positive_seconds_is_422_and_not_saved(client: ContractClient) -> None:
    response = create(client, {**ASLEEP, "params": {"seconds": 0}})

    assert response.status_code == 422
    assert error_of(response.json()) == {
        "code": "validation_error",
        "message": "Параметры запроса не прошли проверку",
        "details": {
            "fields": [
                {
                    "field": "params.seconds",
                    "location": "body",
                    "code": "less_than_minimum",
                    "message": "Значение должно быть не меньше 1",
                }
            ]
        },
    }
    assert client.get("/api/tasks").json()["total"] == 0


def test_e2_2_unknown_type_is_422(client: ContractClient) -> None:
    response = create(client, {"name": "x", "type": "resize_image", "params": {}})

    assert response.status_code == 422
    fields = error_of(response.json())["details"]
    assert fields == {
        "fields": [
            {
                "field": "type",
                "location": "body",
                "code": "unknown_type",
                "message": "Неизвестный тип операции: resize_image",
            }
        ]
    }


def test_e2_missing_idempotency_key_is_422(client: ContractClient) -> None:
    response = client.post("/api/tasks", json=ASLEEP)

    assert response.status_code == 422
    field = error_of(response.json())["details"]
    assert field == {
        "fields": [
            {
                "field": "Idempotency-Key",
                "location": "header",
                "code": "required",
                "message": "Поле обязательно",
            }
        ]
    }


def test_e2_every_violation_is_listed(make_client: ClientFactory) -> None:
    client = make_client()  # Registry по умолчанию: asleep и fetch
    response = create(client, {"name": "", "type": "fetch", "params": {"urls": []}})
    assert response.status_code == 422  # name проверяется до params

    response = create(
        client,
        {
            "name": "x",
            "type": "fetch",
            "params": {"urls": ["ftp://a", "https://b"], "x": 1},
        },
    )

    fields = error_of(response.json())["details"]["fields"]  # pyright: ignore[reportIndexIssue, reportUnknownVariableType]
    assert {(f["field"], f["code"]) for f in fields} == {  # pyright: ignore[reportUnknownVariableType]
        ("params.urls.0", "invalid_url"),
        ("params.x", "unknown_field"),
    }


def test_e2_invalid_uuid_in_path_is_422(client: ContractClient) -> None:
    response = client.get("/api/tasks/not-a-uuid")

    assert response.status_code == 422
    assert error_of(response.json())["details"] == {
        "fields": [
            {
                "field": "task_id",
                "location": "path",
                "code": "invalid_uuid",
                "message": "Ожидается UUID",
            }
        ]
    }


def test_e2_malformed_json_is_422(client: ContractClient) -> None:
    response = client.post(
        "/api/tasks",
        content=b"{not json",
        headers={"Idempotency-Key": "k", "Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert error_of(response.json())["code"] == "validation_error"


def test_internal_error_is_500_without_trace_or_sql(
    make_client: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(raise_server_exceptions=False)

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError('SELECT * FROM jobs WHERE path="C:\\secret\\db.py"')

    monkeypatch.setattr(app_state(client).jobs, "get", broken)
    response = client.get(f"/api/tasks/{uuid4()}", headers={"X-Request-ID": "req-1"})

    assert response.status_code == 500
    assert response.json() == {
        "error": {
            "code": "internal_error",
            "message": "Внутренняя ошибка сервера",
            "details": {},
        }
    }
    assert response.headers["X-Request-ID"] == "req-1"
    for leak in ("SELECT", "secret", "Traceback", ".py"):
        assert leak not in response.text
