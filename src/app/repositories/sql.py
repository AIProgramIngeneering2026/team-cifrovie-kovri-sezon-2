from collections.abc import Sequence
from types import TracebackType
from typing import Self
from uuid import UUID

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.domain.job import Job, JobStatus
from app.domain.proposal import Decision, DecisionChoice, Proposal, ProposalAction
from app.domain.repository import (
    ConcurrentUpdate,
    DuplicateDecision,
    DuplicateIdempotencyKey,
    DuplicateProposal,
    JobPage,
    StoredJob,
)
from app.infrastructure.db import DecisionRecord, JobRecord, ProposalRecord


def _to_job(record: JobRecord) -> Job:
    return Job(
        id=record.id,
        user_id=record.user_id,
        name=record.name,
        type=record.type,
        params=record.params,
        idempotency_key=record.idempotency_key,
        schedule_id=record.schedule_id,
        status=JobStatus(record.status),
        result=record.result,
        error=record.error,
        created_at=record.created_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        deleted_at=record.deleted_at,
        attempt=record.attempt,
        attempt_base=record.attempt_base,
        attempt_deadline=record.attempt_deadline,
    )


def _copy_state(job: Job, record: JobRecord) -> None:
    """Изменяемая часть задания: статус и всё, что меняется вместе с ним."""
    record.status = job.status.value
    record.result = job.result
    record.error = job.error
    record.attempt = job.attempt
    record.attempt_base = job.attempt_base
    record.attempt_deadline = job.attempt_deadline
    record.started_at = job.started_at
    record.finished_at = job.finished_at
    record.deleted_at = job.deleted_at


class SqlJobRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session: AsyncSession = session

    async def add(self, job: Job, fingerprint: str) -> None:
        record = JobRecord(
            id=job.id,
            user_id=job.user_id,
            name=job.name,
            type=job.type,
            params=job.params,
            schedule_id=job.schedule_id,
            idempotency_key=job.idempotency_key,
            request_fingerprint=fingerprint,
            created_at=job.created_at,
        )
        _copy_state(job, record)
        try:
            async with self._session.begin_nested():
                self._session.add(record)
        except IntegrityError as exc:
            raise DuplicateIdempotencyKey(job.idempotency_key) from exc

    async def get(self, job_id: UUID) -> Job | None:
        record = await self._session.get(JobRecord, job_id)
        return None if record is None else _to_job(record)

    async def get_by_idempotency_key(self, user_id: UUID, key: str) -> StoredJob | None:
        record = await self._session.scalar(
            select(JobRecord).where(
                JobRecord.user_id == user_id, JobRecord.idempotency_key == key
            )
        )
        if record is None:
            return None
        return StoredJob(_to_job(record), record.request_fingerprint)

    async def list(
        self,
        user_id: UUID,
        *,
        status: JobStatus | None,
        schedule_id: UUID | None,
        limit: int,
        offset: int,
    ) -> JobPage:
        conditions: list[ColumnElement[bool]] = [
            JobRecord.user_id == user_id,
            JobRecord.deleted_at.is_(None),
        ]
        if status is not None:
            conditions.append(JobRecord.status == status.value)
        if schedule_id is not None:
            conditions.append(JobRecord.schedule_id == schedule_id)
        total = await self._session.scalar(
            select(func.count()).select_from(JobRecord).where(*conditions)
        )
        records = await self._session.scalars(
            select(JobRecord)
            .where(*conditions)
            .order_by(JobRecord.created_at.desc(), JobRecord.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return JobPage(items=[_to_job(r) for r in records], total=int(total or 0))

    async def save(self, job: Job) -> None:
        # Запись уже в сессии после get; version_id_col добавит к UPDATE условие на версию.
        record = await self._session.get(JobRecord, job.id)
        if record is None:
            raise ConcurrentUpdate(job.id)
        _copy_state(job, record)
        try:
            await self._session.flush()
        except StaleDataError as exc:
            raise ConcurrentUpdate(job.id) from exc

    async def remove(self, job_id: UUID) -> None:
        record = await self._session.get(JobRecord, job_id)
        if record is not None:
            await self._session.delete(record)

    async def list_unfinished(self) -> Sequence[Job]:
        active = [JobStatus.CREATED.value, JobStatus.RUNNING.value]
        records = await self._session.scalars(
            select(JobRecord).where(
                JobRecord.status.in_(active), JobRecord.deleted_at.is_(None)
            )
        )
        return [_to_job(r) for r in records]


def _to_proposal(record: ProposalRecord, decision: DecisionRecord | None) -> Proposal:
    return Proposal(
        id=record.id,
        job_id=record.job_id,
        attempt=record.attempt,
        action=ProposalAction(record.action),
        reason=record.reason,
        evidence=record.evidence,  # pyright: ignore[reportArgumentType]
        confidence=record.confidence,
        created_at=record.created_at,
        decision=None
        if decision is None
        else Decision(
            choice=DecisionChoice(decision.choice),
            comment=decision.comment,
            decided_at=decision.decided_at,
        ),
    )


class SqlProposalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session: AsyncSession = session

    async def add(self, proposal: Proposal) -> None:
        record = ProposalRecord(
            id=proposal.id,
            job_id=proposal.job_id,
            attempt=proposal.attempt,
            action=proposal.action.value,
            reason=proposal.reason,
            evidence=proposal.evidence,
            confidence=proposal.confidence,
            status=proposal.status.value,
            created_at=proposal.created_at,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(record)
        except IntegrityError as exc:
            raise DuplicateProposal(proposal.job_id, proposal.attempt) from exc

    async def get(self, proposal_id: UUID) -> Proposal | None:
        record = await self._session.get(ProposalRecord, proposal_id)
        return None if record is None else await self._load(record)

    async def get_for_attempt(self, job_id: UUID, attempt: int) -> Proposal | None:
        record = await self._session.scalar(
            select(ProposalRecord).where(
                ProposalRecord.job_id == job_id, ProposalRecord.attempt == attempt
            )
        )
        return None if record is None else await self._load(record)

    async def add_decision(self, proposal_id: UUID, decision: Decision) -> None:
        try:
            async with self._session.begin_nested():
                self._session.add(
                    DecisionRecord(
                        proposal_id=proposal_id,
                        choice=decision.choice.value,
                        comment=decision.comment,
                        decided_at=decision.decided_at,
                    )
                )
        except IntegrityError as exc:
            raise DuplicateDecision(proposal_id) from exc
        record = await self._session.get(ProposalRecord, proposal_id)
        assert record is not None
        record.status = (
            "accepted" if decision.choice is DecisionChoice.ACCEPT else "rejected"
        )
        await self._session.flush()

    async def _load(self, record: ProposalRecord) -> Proposal:
        decision = await self._session.get(DecisionRecord, record.id)
        return _to_proposal(record, decision)


class SqlUnitOfWork:
    """Одна транзакция БД: commit применяет все изменения, выход без commit — откатывает."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine: AsyncEngine = engine
        self._session: AsyncSession | None = None
        self._jobs: SqlJobRepository | None = None
        self._proposals: SqlProposalRepository | None = None

    @property
    def jobs(self) -> SqlJobRepository:
        assert self._jobs is not None, "репозиторий доступен внутри async with"
        return self._jobs

    @property
    def proposals(self) -> SqlProposalRepository:
        assert self._proposals is not None, "репозиторий доступен внутри async with"
        return self._proposals

    async def __aenter__(self) -> Self:
        self._session = AsyncSession(self._engine, expire_on_commit=False)
        self._jobs = SqlJobRepository(self._session)
        self._proposals = SqlProposalRepository(self._session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        assert self._session is not None
        try:
            await self._session.rollback()
        finally:
            await self._session.close()

    async def commit(self) -> None:
        assert self._session is not None
        await self._session.commit()
