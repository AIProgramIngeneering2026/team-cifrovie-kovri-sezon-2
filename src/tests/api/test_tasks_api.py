import time
from uuid import UUID

from app.domain.job import Job
from app.registry import Registry
from tests.api.conftest import (
    ASLEEP,
    ClientFactory,
    ScriptedAsleep,
    create,
    foreign_job,
    insert_job,
    wait_status,
)
from tests.contract import ContractClient


def test_s1_1_create_returns_201_with_id_status_and_time(
    client: ContractClient,
) -> None:
    response = create(client, ASLEEP)

    assert response.status_code == 201
    task = response.json()
    assert UUID(task["id"])
    assert task["status"] == "created"
    assert task["created_at"]
    assert response.headers["Location"] == f"/api/tasks/{task['id']}"


def test_s1_2_normal_path_create_get_status_and_result(
    make_client: ClientFactory,
) -> None:
    client = make_client()  # настоящий AsleepTool из Registry по умолчанию

    created = create(client, ASLEEP).json()
    finished = wait_status(client, created["id"], "finished")

    assert finished["result"] == {"slept_seconds": 1}
    assert finished["error"] is None
    assert finished["started_at"] and finished["finished_at"]


def test_s1_3_same_key_same_body_returns_existing_without_new_job(
    client: ContractClient, tool: ScriptedAsleep
) -> None:
    first = create(client, ASLEEP, key="double-click")
    second = create(client, ASLEEP, key="double-click")

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert client.get("/api/tasks").json()["total"] == 1
    wait_status(client, first.json()["id"], "finished")
    assert tool.calls == 1  # задание выполнено один раз


def test_s2_1_list_returns_only_own_tasks_newest_first(
    client: ContractClient, database_url: str
) -> None:
    insert_job(database_url, foreign_job())
    ids = [create(client, ASLEEP).json()["id"] for _ in range(3)]

    page = client.get("/api/tasks").json()

    assert [t["id"] for t in page["items"]] == list(reversed(ids))
    assert page["total"] == 3


def test_s2_4_pagination_with_total(client: ContractClient) -> None:
    ids = [create(client, ASLEEP).json()["id"] for _ in range(5)]

    page = client.get("/api/tasks", params={"limit": 2, "offset": 1}).json()

    assert [t["id"] for t in page["items"]] == [ids[3], ids[2]]
    assert (page["total"], page["limit"], page["offset"]) == (5, 2, 1)
    assert client.get("/api/tasks").json()["limit"] == 20


def test_s2_5_filter_by_status_counts_total(
    client: ContractClient, tool: ScriptedAsleep
) -> None:
    tool.outcomes = ["fail", "ok"]
    failed = create(client, ASLEEP).json()["id"]
    wait_status(client, failed, "failed")
    finished = create(client, ASLEEP).json()["id"]
    wait_status(client, finished, "finished")

    page = client.get("/api/tasks", params={"status": "failed"}).json()

    assert [t["id"] for t in page["items"]] == [failed]
    assert page["total"] == 1


def test_s4_2_cancel_running_interrupts_tool(
    client: ContractClient, tool: ScriptedAsleep
) -> None:
    tool.outcomes = ["block"]
    task_id = create(client, ASLEEP).json()["id"]
    wait_status(client, task_id, "running")

    response = client.post(f"/api/tasks/{task_id}/cancel")

    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    deadline = time.monotonic() + 2
    while tool.interrupted == 0 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert tool.interrupted == 1
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "cancelled"


def test_s6_1_retry_failed_runs_again_with_same_id(
    client: ContractClient, tool: ScriptedAsleep
) -> None:
    tool.outcomes = ["fail", "ok"]
    task_id = create(client, ASLEEP).json()["id"]
    failed = wait_status(client, task_id, "failed")
    assert failed["error"]["code"] == "http_status"

    response = client.post(f"/api/tasks/{task_id}/retry")

    assert response.status_code == 200
    assert response.json()["id"] == task_id
    assert response.json()["error"] is None
    finished = wait_status(client, task_id, "finished")
    assert finished["result"] == {"slept_seconds": 1}
    assert tool.calls == 2


def test_request_id_is_returned(client: ContractClient) -> None:
    given = client.get("/api/tasks", headers={"X-Request-ID": "abc-123"})
    generated = client.get("/api/tasks")

    assert given.headers["X-Request-ID"] == "abc-123"
    assert UUID(generated.headers["X-Request-ID"])


def test_task_and_result_survive_restart(make_client: ClientFactory) -> None:
    first = make_client()
    task_id = create(first, ASLEEP).json()["id"]
    wait_status(first, task_id, "finished")
    first.__exit__(None, None, None)

    restarted = make_client()
    task = restarted.get(f"/api/tasks/{task_id}").json()

    assert task["status"] == "finished"
    assert task["result"] == {"slept_seconds": 1}


def test_unfinished_task_is_run_after_restart(
    make_client: ClientFactory, database_url: str, tool: ScriptedAsleep
) -> None:
    job = Job(
        user_id=UUID("00000000-0000-0000-0000-000000000001"),
        name="pause",
        type="asleep",
        params={"seconds": 1},
        idempotency_key="left-over",
    )
    insert_job(
        database_url, job
    )  # сохранено, но сообщение очереди потеряно при остановке

    client = make_client(Registry([tool]))

    assert wait_status(client, str(job.id), "finished")["result"] == {
        "slept_seconds": 1
    }
