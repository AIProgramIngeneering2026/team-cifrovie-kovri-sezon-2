import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from app.domain.job import Job, JobStatus
from app.domain.repository import DuplicateIdempotencyKey
from app.infrastructure.db import create_engine
from app.registry import Registry
from app.repositories.sql import SqlUnitOfWork
from app.services.jobs import JobService, WorkerTasks
from app.tools.asleep import AsleepTool

USER = uuid4()


def new_job(key: str = "k") -> Job:
    return Job(
        user_id=USER,
        name="p",
        type="asleep",
        params={"seconds": 1},
        idempotency_key=key,
    )


class NoQueue:
    async def enqueue(self, job_id: UUID, attempt: int = 1, delay: float = 0.0) -> None:
        pass

    def abort(self, job_id: UUID) -> None:
        pass


def test_job_round_trips_all_fields(database_url: str) -> None:
    async def scenario() -> None:
        engine = create_engine(database_url)
        job = new_job()
        async with SqlUnitOfWork(engine) as uow:
            await uow.jobs.add(job, "fp")
            await uow.commit()
        async with SqlUnitOfWork(engine) as uow:
            loaded = await uow.jobs.get(job.id)
            stored = await uow.jobs.get_by_idempotency_key(USER, "k")
        await engine.dispose()
        assert loaded == job
        assert stored is not None and stored.fingerprint == "fp"

    asyncio.run(scenario())


def test_status_and_result_are_written_in_one_transaction(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сбой при commit не оставляет «finished без результата» или «результат без finished»."""

    async def scenario() -> None:
        engine = create_engine(database_url)
        job = new_job()
        async with SqlUnitOfWork(engine) as uow:
            await uow.jobs.add(job, "fp")
            await uow.commit()
        worker = WorkerTasks(lambda: SqlUnitOfWork(engine))
        started = await worker.start(str(job.id), 1, timedelta(minutes=1))
        assert started is not None

        async def failing_commit(self: SqlUnitOfWork) -> None:
            raise ConnectionError("соединение с базой потеряно")

        with monkeypatch.context() as m:
            m.setattr(SqlUnitOfWork, "commit", failing_commit)
            with pytest.raises(ConnectionError):
                await worker.finish(str(job.id), {"slept_seconds": 1}, started.attempt)

        async with SqlUnitOfWork(engine) as uow:
            after_failure = await uow.jobs.get(job.id)
        assert after_failure is not None
        assert (after_failure.status, after_failure.result) == (JobStatus.RUNNING, None)

        await worker.finish(str(job.id), {"slept_seconds": 1}, started.attempt)
        async with SqlUnitOfWork(engine) as uow:
            done = await uow.jobs.get(job.id)
        await engine.dispose()
        assert done is not None
        assert (done.status, done.result) == (JobStatus.FINISHED, {"slept_seconds": 1})

    asyncio.run(scenario())


def test_duplicate_key_is_rejected_by_database(database_url: str) -> None:
    async def scenario() -> None:
        engine = create_engine(database_url)
        async with SqlUnitOfWork(engine) as uow:
            await uow.jobs.add(new_job("same"), "fp")
            await uow.commit()
        async with SqlUnitOfWork(engine) as uow:
            with pytest.raises(DuplicateIdempotencyKey):
                await uow.jobs.add(new_job("same"), "fp")
        await engine.dispose()

    asyncio.run(scenario())


def test_s1_3_concurrent_requests_with_same_key_create_one_job(
    database_url: str,
) -> None:
    """Двойной клик: параллельные запросы с одним ключом — одно задание."""

    async def scenario() -> None:
        engine = create_engine(database_url)
        service = JobService(
            lambda: SqlUnitOfWork(engine), Registry([AsleepTool()]), NoQueue()
        )
        results = await asyncio.gather(
            *(
                service.create(USER, "click", "p", "asleep", {"seconds": 1})
                for _ in range(5)
            )
        )
        page = await service.list(USER)
        await engine.dispose()
        assert len({job.id for job, _ in results}) == 1
        assert sum(created for _, created in results) == 1
        assert page.total == 1

    asyncio.run(scenario())
