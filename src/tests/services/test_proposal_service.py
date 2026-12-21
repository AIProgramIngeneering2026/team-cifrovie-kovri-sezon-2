import asyncio
from datetime import UTC, datetime
from typing import override
from uuid import uuid4

import pytest

from app.domain.job import Job, JobStatus
from app.domain.proposal import DecisionChoice, ProposalAlreadyDecided
from app.repositories.memory import InMemoryStore, InMemoryUnitOfWork
from app.services.proposals import ProposalService, UnknownProposal
from app.tools.proposal_agent import MockProposalAgent

USER = uuid4()


class Gate:
    """Первые два commit ждут друг друга: обе транзакции прочитали одно и то же состояние."""

    def __init__(self) -> None:
        self._barrier: asyncio.Barrier = asyncio.Barrier(2)
        self._left: int = 2

    async def wait(self) -> None:
        if self._left > 0:
            self._left -= 1
            _ = await self._barrier.wait()


class RacingUnitOfWork(InMemoryUnitOfWork):
    def __init__(self, store: InMemoryStore, gate: Gate) -> None:
        super().__init__(store)
        self._gate: Gate = gate

    @override
    async def commit(self) -> None:
        await self._gate.wait()
        await super().commit()


def finished_fetch(store: InMemoryStore) -> Job:
    job = Job(
        user_id=USER,
        name="fetch",
        type="fetch",
        params={"urls": ["https://api.example.com/a"]},
        idempotency_key=str(uuid4()),
        status=JobStatus.FINISHED,
        result=[
            {
                "url": "https://api.example.com/a",
                "ok": False,
                "status_code": 503,
                "content_type": "text/plain",
                "body": None,
                "error": {"code": "http_status", "message": "503"},
            }
        ],
        attempt=1,
        finished_at=datetime.now(UTC),
    )

    async def add() -> None:
        async with InMemoryUnitOfWork(store) as uow:
            await uow.jobs.add(job, "fp")
            await uow.commit()

    asyncio.run(add())
    return job


def racing_service(store: InMemoryStore) -> ProposalService:
    gate = Gate()
    return ProposalService(lambda: RacingUnitOfWork(store, gate), MockProposalAgent())


def test_8_5_parallel_analysis_of_one_attempt_returns_one_proposal() -> None:
    store = InMemoryStore()
    job = finished_fetch(store)
    service = racing_service(store)

    async def scenario() -> None:
        first, second = await asyncio.gather(
            service.request(USER, job.id), service.request(USER, job.id)
        )
        assert first.proposal.id == second.proposal.id
        assert first.proposal == second.proposal
        assert sorted([first.created, second.created]) == [False, True]

    asyncio.run(scenario())
    assert len(store.proposals) == 1


def test_8_5_parallel_opposite_decisions_keep_one_and_conflict_other() -> None:
    store = InMemoryStore()
    job = finished_fetch(store)
    plain = ProposalService(lambda: InMemoryUnitOfWork(store), MockProposalAgent())
    proposal = asyncio.run(plain.request(USER, job.id)).proposal
    service = racing_service(store)

    async def scenario() -> list[object]:
        return [
            *await asyncio.gather(
                service.decide(
                    USER, proposal.id, DecisionChoice.ACCEPT, "Сверю журнал"
                ),
                service.decide(USER, proposal.id, DecisionChoice.REJECT, "Не нужно"),
                return_exceptions=True,
            )
        ]

    outcomes = asyncio.run(scenario())

    conflicts = [o for o in outcomes if isinstance(o, ProposalAlreadyDecided)]
    assert len(conflicts) == 1
    stored = store.decisions[proposal.id]
    winner = next(o for o in outcomes if not isinstance(o, BaseException))
    assert winner.decision == stored  # pyright: ignore[reportAttributeAccessIssue]
    read = asyncio.run(plain.get(USER, job.id))
    assert read.decision == stored


def test_8_4_decision_of_foreign_or_unknown_proposal_is_not_found() -> None:
    store = InMemoryStore()
    job = finished_fetch(store)
    service = ProposalService(lambda: InMemoryUnitOfWork(store), MockProposalAgent())
    proposal = asyncio.run(service.request(USER, job.id)).proposal

    with pytest.raises(UnknownProposal):
        _ = asyncio.run(
            service.decide(uuid4(), proposal.id, DecisionChoice.ACCEPT, "чужое")
        )
    with pytest.raises(UnknownProposal):
        _ = asyncio.run(service.decide(USER, uuid4(), DecisionChoice.ACCEPT, "нет"))
    assert store.decisions == {}
