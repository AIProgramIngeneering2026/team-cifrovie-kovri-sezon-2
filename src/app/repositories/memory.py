import copy
from collections.abc import Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import Self
from uuid import UUID

from app.domain.job import Job, JobStatus
from app.domain.proposal import Decision, Proposal
from app.domain.repository import (
    ConcurrentUpdate,
    DuplicateDecision,
    DuplicateIdempotencyKey,
    DuplicateProposal,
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
    proposals: dict[UUID, Proposal] = field(default_factory=dict)
    decisions: dict[UUID, Decision] = field(default_factory=dict)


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


class InMemoryProposalRepository:
    """Уникальность попытки и решения проверяется и при записи, и при commit — как ограничения БД."""

    def __init__(self, store: InMemoryStore) -> None:
        self._store: InMemoryStore = store
        self._pending: dict[UUID, Proposal] = {}
        self._decisions: dict[UUID, Decision] = {}

    def _taken(self, proposal: Proposal, among: list[Proposal]) -> bool:
        return any(
            p.job_id == proposal.job_id and p.attempt == proposal.attempt for p in among
        )

    async def add(self, proposal: Proposal) -> None:
        if self._taken(
            proposal, [*self._store.proposals.values(), *self._pending.values()]
        ):
            raise DuplicateProposal(proposal.job_id, proposal.attempt)
        self._pending[proposal.id] = copy.deepcopy(proposal)

    async def get(self, proposal_id: UUID) -> Proposal | None:
        proposal = self._store.proposals.get(proposal_id)
        return None if proposal is None else self._read(proposal)

    async def get_for_attempt(self, job_id: UUID, attempt: int) -> Proposal | None:
        for proposal in self._store.proposals.values():
            if proposal.job_id == job_id and proposal.attempt == attempt:
                return self._read(proposal)
        return None

    async def add_decision(self, proposal_id: UUID, decision: Decision) -> None:
        if proposal_id in self._store.decisions or proposal_id in self._decisions:
            raise DuplicateDecision(proposal_id)
        self._decisions[proposal_id] = decision

    def _read(self, proposal: Proposal) -> Proposal:
        result = copy.deepcopy(proposal)
        result.decision = self._store.decisions.get(proposal.id)
        return result

    def apply(self) -> None:
        stored = list(self._store.proposals.values())
        if any(self._taken(p, stored) for p in self._pending.values()):
            raise DuplicateProposal()
        if any(pid in self._store.decisions for pid in self._decisions):
            raise DuplicateDecision()
        self._store.proposals.update(self._pending)
        self._store.decisions.update(self._decisions)
        self.rollback()

    def rollback(self) -> None:
        self._pending.clear()
        self._decisions.clear()


class InMemoryUnitOfWork:
    def __init__(self, store: InMemoryStore) -> None:
        self.jobs: InMemoryJobRepository = InMemoryJobRepository(store)
        self.proposals: InMemoryProposalRepository = InMemoryProposalRepository(store)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.jobs.rollback()
        self.proposals.rollback()

    async def commit(self) -> None:
        self.proposals.apply()
        self.jobs.apply()
