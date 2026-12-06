import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from app.domain.job import InvalidTransition, JobStatus
from app.registry import Registry
from app.repositories.memory import InMemoryStore, InMemoryUnitOfWork
from app.services.jobs import (
    IdempotencyKeyMismatch,
    JobNotFound,
    JobService,
    ServiceUnavailable,
    WorkerTasks,
)
from app.services.validation import ValidationFailed
from app.tools.asleep import AsleepTool

USER = uuid4()


class RecordingQueue:
    """Очередь, которая ничего не выполняет: задание остаётся в created."""

    def __init__(self, broken: bool = False) -> None:
        self.broken: bool = broken
        self.enqueued: list[UUID] = []
        self.aborted: list[UUID] = []

    async def enqueue(self, job_id: UUID, attempt: int = 1, delay: float = 0.0) -> None:
        if self.broken:
            raise ConnectionError("очередь недоступна")
        self.enqueued.append(job_id)

    def abort(self, job_id: UUID) -> None:
        self.aborted.append(job_id)


def make_service(
    queue: RecordingQueue | None = None,
) -> tuple[JobService, RecordingQueue]:
    store = InMemoryStore()
    queue = queue or RecordingQueue()
    service = JobService(
        lambda: InMemoryUnitOfWork(store), Registry([AsleepTool()]), queue
    )
    return service, queue


def test_s1_1_create_saves_and_enqueues() -> None:
    async def scenario() -> None:
        service, queue = make_service()
        job, created = await service.create(USER, "k", "p", "asleep", {"seconds": 5})
        assert created
        assert queue.enqueued == [job.id]
        assert (await service.get(USER, job.id)).status is JobStatus.CREATED

    asyncio.run(scenario())


def test_s1_4_same_key_other_body_is_mismatch() -> None:
    async def scenario() -> None:
        service, queue = make_service()
        _ = await service.create(USER, "k", "p", "asleep", {"seconds": 5})
        with pytest.raises(IdempotencyKeyMismatch):
            _ = await service.create(USER, "k", "p", "asleep", {"seconds": 6})
        with pytest.raises(IdempotencyKeyMismatch):
            _ = await service.create(USER, "k", "other name", "asleep", {"seconds": 5})
        assert len(queue.enqueued) == 1

    asyncio.run(scenario())


def test_s1_3_key_is_per_user() -> None:
    async def scenario() -> None:
        service, _ = make_service()
        mine, _ = await service.create(USER, "k", "p", "asleep", {"seconds": 5})
        theirs, created = await service.create(
            uuid4(), "k", "p", "asleep", {"seconds": 5}
        )
        assert created and theirs.id != mine.id

    asyncio.run(scenario())


def test_s1_5_job_is_not_kept_when_queue_is_unavailable() -> None:
    async def scenario() -> None:
        service, _ = make_service(RecordingQueue(broken=True))
        with pytest.raises(ServiceUnavailable):
            _ = await service.create(USER, "k", "p", "asleep", {"seconds": 5})
        assert (await service.list(USER)).total == 0

    asyncio.run(scenario())


def test_s4_1_cancel_created_job() -> None:
    async def scenario() -> None:
        service, queue = make_service()
        job, _ = await service.create(USER, "k", "p", "asleep", {"seconds": 5})

        cancelled = await service.cancel(USER, job.id)

        assert cancelled.status is JobStatus.CANCELLED
        assert queue.aborted == [job.id]
        assert (await service.get(USER, job.id)).status is JobStatus.CANCELLED

    asyncio.run(scenario())


def test_s4_2_result_after_cancel_of_running_job_is_discarded() -> None:
    """job-lifecycle.md: finish не из running отбрасывается, задание остаётся cancelled."""

    async def scenario() -> None:
        store = InMemoryStore()
        service = JobService(
            lambda: InMemoryUnitOfWork(store),
            Registry([AsleepTool()]),
            RecordingQueue(),
        )
        worker = WorkerTasks(lambda: InMemoryUnitOfWork(store))
        job, _ = await service.create(USER, "k", "p", "asleep", {"seconds": 5})
        started = await worker.start(str(job.id), 1, timedelta(minutes=1))
        assert started is not None
        _ = await service.cancel(USER, job.id)

        await worker.finish(str(job.id), {"slept_seconds": 5}, started.attempt)

        stored = await service.get(USER, job.id)
        assert (stored.status, stored.result) == (JobStatus.CANCELLED, None)

    asyncio.run(scenario())


def test_s6_2_retry_created_is_rejected_and_state_kept() -> None:
    async def scenario() -> None:
        service, _ = make_service()
        job, _ = await service.create(USER, "k", "p", "asleep", {"seconds": 5})
        with pytest.raises(InvalidTransition):
            _ = await service.retry(USER, job.id)
        assert (await service.get(USER, job.id)).status is JobStatus.CREATED

    asyncio.run(scenario())


def test_s2_2_other_users_job_is_not_found() -> None:
    async def scenario() -> None:
        service, _ = make_service()
        job, _ = await service.create(USER, "k", "p", "asleep", {"seconds": 5})
        with pytest.raises(JobNotFound):
            _ = await service.get(uuid4(), job.id)
        with pytest.raises(JobNotFound):
            _ = await service.cancel(uuid4(), job.id)

    asyncio.run(scenario())


def test_e2_1_invalid_params_are_not_saved() -> None:
    async def scenario() -> None:
        service, queue = make_service()
        with pytest.raises(ValidationFailed) as exc:
            _ = await service.create(USER, "k", "p", "asleep", {"seconds": "5"})
        assert [(f.field, f.code) for f in exc.value.fields] == [
            ("params.seconds", "invalid_type")
        ]
        assert queue.enqueued == []

    asyncio.run(scenario())
