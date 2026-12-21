from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from alembic import command
from sqlalchemy import create_engine, inspect, text

from app.domain.job import Job, JobStatus
from app.main import create_app
from app.registry import Registry
from app.settings import Settings
from app.tools.fetch import FetchTool
from tests.api.conftest import insert_job
from tests.conftest import TEST_DATABASE_URL, reset_postgres
from tests.contract import ContractClient
from tests.db import alembic_config, sync_url
from tests.fakes import FakeHttp

URL = "https://down.example.com/data"


def old_job() -> Job:
    """Задание, завершённое до обновления: таймаут при отправке, как в примере приёмки."""
    return Job(
        user_id=Settings().default_user_id,
        name="уведомление",
        type="fetch",
        params={"urls": [URL]},
        idempotency_key=str(uuid4()),
        status=JobStatus.FINISHED,
        result=[
            {
                "url": URL,
                "ok": False,
                "status_code": None,
                "content_type": None,
                "body": None,
                "error": {"code": "timeout", "message": "Таймаут ответа"},
            }
        ],
        attempt=1,
        started_at=datetime(2026, 12, 20, 11, 59, tzinfo=UTC),
        finished_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )


def old_client_reads(database_url: str, task_id: str) -> dict[str, object]:
    """Старый клиент знает только GET /api/tasks/{id}."""
    with ContractClient(create_app(Settings(database_url=database_url))) as client:
        response = client.get(f"/api/tasks/{task_id}")
        assert response.status_code == 200
        return response.json()  # pyright: ignore[reportAny]


def test_8_4_migration_keeps_old_result_and_adds_proposal_after_restart(
    tmp_path: Path,
) -> None:
    if TEST_DATABASE_URL:
        reset_postgres(TEST_DATABASE_URL)
        database_url = TEST_DATABASE_URL
    else:
        database_url = f"sqlite+aiosqlite:///{(tmp_path / 'old.db').as_posix()}"
    config = alembic_config(database_url)

    # База предыдущей версии: только таблица jobs и завершённое задание.
    command.upgrade(config, "0001")
    job = old_job()
    insert_job(database_url, job)
    task_id = str(job.id)
    before = old_client_reads(database_url, task_id)

    command.upgrade(config, "head")
    engine = create_engine(sync_url(database_url))
    with engine.connect() as conn:
        tables = set(inspect(conn).get_table_names())
        assert {"job_proposals", "proposal_decisions"} <= tables
        assert conn.execute(text("SELECT count(*) FROM job_proposals")).scalar() == 0
    engine.dispose()

    http = FakeHttp({})
    app = create_app(
        Settings(database_url=database_url), registry=Registry([FetchTool()]), http=http
    )
    with ContractClient(app) as client:
        assert client.get(f"/api/tasks/{task_id}").json() == before
        missing = client.get(f"/api/tasks/{task_id}/proposal")
        assert missing.status_code == 404  # рекомендации у старого задания ещё нет

        proposal = client.post(f"/api/tasks/{task_id}/proposal")
        assert proposal.status_code == 201
        assert proposal.json()["action"] == "check_upstream_service"
        assert {"field": "result[0].error_code", "value": "timeout"} in proposal.json()[
            "evidence"
        ]
        decided = client.post(
            f"/api/proposals/{proposal.json()['id']}/decision",
            json={"choice": "accept", "comment": "Сверю с журналом провайдера"},
        ).json()
    assert http.requested == []  # уведомление не отправлено повторно

    # Перезапуск: новое приложение на той же базе видит и совет, и решение.
    with ContractClient(create_app(Settings(database_url=database_url))) as client:
        read = client.get(f"/api/tasks/{task_id}/proposal").json()
    assert read == decided
    assert read["decision"]["comment"] == "Сверю с журналом провайдера"
    assert old_client_reads(database_url, task_id) == before

    # Откат миграции убирает только новые таблицы: старый клиент читает тот же результат.
    command.downgrade(config, "0001")
    assert old_client_reads(database_url, task_id) == before
