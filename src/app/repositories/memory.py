import copy
from collections.abc import Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import Self
from uuid import UUID

from app.domain.job import Job, JobStatus
from app.domain.repository import (
    ConcurrentUpdate,
    DuplicateIdempotencyKey,
    JobPage,
    StoredJob,
)


@dataclass
class _Row:
    job: Job
    fingerprint: str
    version: int = 1


@dataclass
class InMemoryStore:
    """Данные «базы» для модульных тестов; живут, пока жив объект."""

    rows: dict[UUID, _Row] = field(default_factory=dict)


class InMemoryJobRepository:
    """Те же правила, что у SQL-хранилища: копии вместо общих объектов, запись — при commit."""

    def __init__(self, store: InMemoryStore) -> None:
        self._store: InMemoryStore = store
        self._loaded: dict[UUID, int] = {}
        self._pending: dict[UUID, _Row] = {}
        self._removed: set[UUID] = set()

    def _read(self, row: _Row) -> Job:
        self._loaded[row.job.id] = row.version
        return copy.deepcopy(row.job)

    async def add(self, job: Job, fingerprint: str) -> None:
        rows = [*self._store.rows.values(), *self._pending.values()]
        if any(
            r.job.user_id == job.user_id
            and r.job.idempotency_key == job.idempotency_key
            for r in rows
        ):
            raise DuplicateIdempotencyKey(job.idempotency_key)
        self._pending[job.id] = _Row(copy.deepcopy(job), fingerprint, version=0)

    async def get(self, job_id: UUID) -> Job | None:
        row = self._store.rows.get(job_id)
        return None if row is None else self._read(row)

    async def get_by_idempotency_key(self, user_id: UUID, key: str) -> StoredJob | None:
        for row in self._store.rows.values():
            if row.job.user_id == user_id and row.job.idempotency_key == key:
                return StoredJob(self._read(row), row.fingerprint)
        return None

    async def list(
        self,
        user_id: UUID,
        *,
        status: JobStatus | None,
        schedule_id: UUID | None,
        limit: int,
        offset: int,
    ) -> JobPage:
        jobs = [
            r.job
            for r in self._store.rows.values()
            if r.job.user_id == user_id
            and r.job.deleted_at is None
            and (status is None or r.job.status == status)
            and (schedule_id is None or r.job.schedule_id == schedule_id)
        ]
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        page = [copy.deepcopy(j) for j in jobs[offset : offset + limit]]
        return JobPage(items=page, total=len(jobs))

    async def save(self, job: Job) -> None:
        version = self._loaded.get(job.id)
        if version is None:
            raise KeyError(job.id)
        row = self._store.rows[job.id]
        self._pending[job.id] = _Row(copy.deepcopy(job), row.fingerprint, version)

    async def remove(self, job_id: UUID) -> None:
        self._removed.add(job_id)

    async def list_unfinished(self) -> Sequence[Job]:
        active = {JobStatus.CREATED, JobStatus.RUNNING}
        return [
            copy.deepcopy(r.job)
            for r in self._store.rows.values()
            if r.job.status in active and r.job.deleted_at is None
        ]

    def apply(self) -> None:
        rows = self._store.rows
        for job_id, row in self._pending.items():
            current = rows.get(job_id)
            if row.version and (current is None or current.version != row.version):
                raise ConcurrentUpdate(job_id)
        for job_id, row in self._pending.items():
            rows[job_id] = _Row(row.job, row.fingerprint, row.version + 1)
        for job_id in self._removed:
            _ = rows.pop(job_id, None)
        self.rollback()

    def rollback(self) -> None:
        self._pending.clear()
        self._removed.clear()


class InMemoryUnitOfWork:
    def __init__(self, store: InMemoryStore) -> None:
        self.jobs: InMemoryJobRepository = InMemoryJobRepository(store)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.jobs.rollback()

    async def commit(self) -> None:
        self.jobs.apply()
