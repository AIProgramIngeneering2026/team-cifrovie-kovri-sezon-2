import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Never
from uuid import UUID

from app.domain.job import Job
from app.domain.proposal import (
    AgentAnswer,
    DecisionChoice,
    InvalidAdvice,
    Proposal,
    ProposalAgentAdvice,
    ProposalAgentInput,
    TaskNotFinished,
    build_context,
    ensure_analyzable,
    parse_advice,
)
from app.domain.repository import ConcurrentUpdate, DuplicateDecision, DuplicateProposal
from app.domain.tool import HttpAdapterError, HttpResponse, HttpStream, Tool
from app.services.jobs import JobNotFound, UnitOfWorkFactory

logger = logging.getLogger(__name__)

type AgentTool = Tool[ProposalAgentInput, AgentAnswer]

_RETRIES = 5


class ProposalNotFound(Exception):
    """У видимого задания нет предложения для попытки; в API — 404 proposal_not_found."""

    code: str = "proposal_not_found"

    def __init__(self, job_id: UUID, attempt: int) -> None:
        super().__init__("Для этой попытки задания предложение ещё не создано")
        self.job_id: UUID = job_id
        self.attempt: int = attempt


class UnknownProposal(Exception):
    """Предложения нет или оно относится к чужому/удалённому заданию; в API — 404 not_found."""

    code: str = "not_found"

    def __init__(self, proposal_id: UUID) -> None:
        super().__init__("Предложение не найдено")
        self.proposal_id: UUID = proposal_id


class ProposalRejected(Exception):
    """Агент не ответил вовремя или ответ не прошёл проверку: предложение не сохранено."""

    def __init__(self, code: str, message: str, job_id: UUID, attempt: int) -> None:
        super().__init__(message)
        self.code: str = code
        self.job_id: UUID = job_id
        self.attempt: int = attempt


class _NoNetwork:
    """Агенту сеть не нужна: любая попытка внешнего вызова — ошибка, счётчик операций не растёт."""

    async def get(
        self, url: str, *, max_bytes: int, required_headers: Sequence[str] = ()
    ) -> HttpResponse:
        raise HttpAdapterError("network_error", "агенту запрещены внешние запросы")

    def stream(self, url: str, *, max_bytes: int) -> HttpStream:
        raise HttpAdapterError("network_error", "агенту запрещены внешние запросы")


@dataclass(frozen=True)
class _AgentContext:
    job_id: str
    attempt: int
    http: _NoNetwork


@dataclass(frozen=True)
class Analysis:
    proposal: Proposal
    created: bool


class ProposalService:
    """Агент советует, оператор решает: сервис не меняет Job и не выполняет предложенное действие."""

    def __init__(
        self, uow: UnitOfWorkFactory, agent: AgentTool, timeout: float | None = None
    ) -> None:
        self._uow: UnitOfWorkFactory = uow
        self._agent: AgentTool = agent
        self._timeout: float = (
            timeout if timeout is not None else float(agent.timeout_seconds)
        )

    async def request(self, user_id: UUID, job_id: UUID) -> Analysis:
        """Предложение по текущей завершённой попытке: сохранённое или новое от агента."""
        async with self._uow() as uow:
            job = _visible(await uow.jobs.get(job_id), user_id, job_id)
            ensure_analyzable(job)  # до вызова агента: тип и статус
            existing = await uow.proposals.get_for_attempt(job.id, job.attempt)
            if existing is not None:
                return Analysis(existing, created=False)
            context = build_context(job)

        proposal = Proposal.from_advice(await self._ask(context), context)

        for _ in range(_RETRIES):
            async with self._uow() as uow:
                job = _visible(await uow.jobs.get(job_id), user_id, job_id)
                # Пока агент думал, задание могли повторить: совет к старой попытке не сохраняем.
                if job.attempt != context.attempt:
                    raise TaskNotFinished(job.id, job.status)
                ensure_analyzable(job)
                existing = await uow.proposals.get_for_attempt(job.id, job.attempt)
                if existing is not None:
                    return Analysis(existing, created=False)
                try:
                    await uow.proposals.add(proposal)
                    await uow.commit()
                except DuplicateProposal:
                    continue  # параллельный анализ успел раньше — вернём его предложение
            logger.info(
                "Предложение агента сохранено",
                extra={
                    "event": "proposal.created",
                    "job_id": str(job_id),
                    "proposal_id": str(proposal.id),
                    "attempt": proposal.attempt,
                    "action": proposal.action.value,
                    "confidence": proposal.confidence,
                },
            )
            return Analysis(proposal, created=True)
        raise ConcurrentUpdate(job_id)

    async def get(
        self, user_id: UUID, job_id: UUID, attempt: int | None = None
    ) -> Proposal:
        """Только чтение: агент не вызывается, предложение не создаётся."""
        async with self._uow() as uow:
            job = _visible(await uow.jobs.get(job_id), user_id, job_id)
            wanted = attempt if attempt is not None else job.attempt
            proposal = await uow.proposals.get_for_attempt(job.id, wanted)
        if proposal is None:
            raise ProposalNotFound(job_id, wanted)
        return proposal

    async def decide(
        self, user_id: UUID, proposal_id: UUID, choice: DecisionChoice, comment: str
    ) -> Proposal:
        """Первое решение окончательно; повтор того же возвращает сохранённое, другое — 409."""
        for _ in range(_RETRIES):
            async with self._uow() as uow:
                proposal = await uow.proposals.get(proposal_id)
                if proposal is None:
                    raise UnknownProposal(proposal_id)
                job = await uow.jobs.get(proposal.job_id)
                if job is None or job.user_id != user_id or job.deleted_at is not None:
                    raise UnknownProposal(proposal_id)
                if not proposal.decide(choice, comment):
                    return proposal  # повтор потерянного ответа: прежние время и комментарий
                assert proposal.decision is not None
                try:
                    await uow.proposals.add_decision(proposal.id, proposal.decision)
                    await uow.commit()
                except DuplicateDecision:
                    continue  # другой оператор успел раньше — сверимся с его решением
            logger.info(
                "Решение оператора сохранено",
                extra={
                    "event": "proposal.decided",
                    "job_id": str(proposal.job_id),
                    "proposal_id": str(proposal.id),
                    "attempt": proposal.attempt,
                    "choice": choice.value,
                },
            )
            return proposal
        raise ConcurrentUpdate(proposal_id)

    async def _ask(self, context: ProposalAgentInput) -> ProposalAgentAdvice:
        ctx = _AgentContext(context.job_id, context.attempt, _NoNetwork())
        try:
            async with asyncio.timeout(self._timeout):
                answer = await self._agent.run(context, ctx)
        except TimeoutError:
            self._reject(
                context, "timeout", "proposal_timeout", "Агент не ответил вовремя"
            )
        except Exception:
            logger.exception(
                "Агент завершился ошибкой", extra={"job_id": context.job_id}
            )
            self._reject(
                context,
                "agent_error",
                "proposal_invalid_response",
                "Ответ агента не прошёл проверку предложения",
            )
        try:
            return parse_advice(answer.root, context)
        except InvalidAdvice as exc:
            self._reject(
                context,
                exc.reason,
                "proposal_invalid_response",
                "Ответ агента не прошёл проверку предложения",
                exc.fields,
            )

    def _reject(
        self,
        context: ProposalAgentInput,
        reason: str,
        code: str,
        message: str,
        fields: Sequence[str] = (),
    ) -> Never:
        # В журнал — только код причины и имена полей: ни значений ответа, ни контекста.
        logger.warning(
            "Ответ агента отклонён",
            extra={
                "event": "proposal.rejected",
                "job_id": context.job_id,
                "attempt": context.attempt,
                "error_code": code,
                "reason": reason,
                "fields": list(fields),
            },
        )
        raise ProposalRejected(code, message, UUID(context.job_id), context.attempt)


def _visible(job: Job | None, user_id: UUID, job_id: UUID) -> Job:
    if job is None or job.user_id != user_id or job.deleted_at is not None:
        raise JobNotFound(job_id)
    return job
