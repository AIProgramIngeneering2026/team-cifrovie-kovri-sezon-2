from datetime import datetime
from typing import ClassVar, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from app.domain.job import Job, JobStatus
from app.domain.proposal import (
    MAX_TEXT,
    DecisionChoice,
    Proposal,
    ProposalAction,
    ProposalStatus,
)
from app.domain.repository import JobPage


class TaskCreate(BaseModel):
    """Тело POST /api/tasks; params проверяет схема Tool указанного типа (tool-contract.md)."""

    name: str = Field(min_length=1, max_length=200)
    type: str
    params: dict[str, JsonValue]


class Task(BaseModel):
    id: UUID
    name: str
    type: str
    status: JobStatus
    params: dict[str, JsonValue]
    result: JsonValue
    error: dict[str, JsonValue] | None
    schedule_id: UUID | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @classmethod
    def from_job(cls, job: Job) -> Task:
        return cls.model_validate(
            {
                "id": job.id,
                "name": job.name,
                "type": job.type,
                "status": job.status,
                "params": job.params,
                # Результат виден только в finished, ошибка — только в failed (Task в openapi.yaml).
                "result": job.result if job.status is JobStatus.FINISHED else None,
                "error": job.error if job.status is JobStatus.FAILED else None,
                "schedule_id": job.schedule_id,
                "created_at": job.created_at,
                "started_at": job.started_at,
                "finished_at": job.finished_at,
            }
        )


class TaskPage(BaseModel):
    items: list[Task]
    total: int
    limit: int
    offset: int

    @classmethod
    def from_page(cls, page: JobPage, limit: int, offset: int) -> TaskPage:
        return cls(
            items=[Task.from_job(j) for j in page.items],
            total=page.total,
            limit=limit,
            offset=offset,
        )


class ProposalDecision(BaseModel):
    choice: DecisionChoice
    comment: str
    decided_at: datetime


class ProposalOut(BaseModel):
    """Схема Proposal в openapi.yaml: совет агента и, отдельно, решение оператора."""

    id: UUID
    task_id: UUID
    attempt: int
    status: ProposalStatus
    action: ProposalAction
    reason: str
    evidence: list[dict[str, JsonValue]]
    confidence: float
    created_at: datetime
    decision: ProposalDecision | None

    @classmethod
    def from_proposal(cls, proposal: Proposal) -> ProposalOut:
        decision = proposal.decision
        return cls(
            id=proposal.id,
            task_id=proposal.job_id,
            attempt=proposal.attempt,
            status=proposal.status,
            action=proposal.action,
            reason=proposal.reason,
            evidence=proposal.evidence,
            confidence=proposal.confidence,
            created_at=proposal.created_at,
            decision=None
            if decision is None
            else ProposalDecision(
                choice=decision.choice,
                comment=decision.comment,
                decided_at=decision.decided_at,
            ),
        )


class ProposalDecisionRequest(BaseModel):
    """Тело POST /api/proposals/{proposal_id}/decision; время решения ставит сервер."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    choice: DecisionChoice
    comment: str = Field(min_length=1, max_length=MAX_TEXT)

    @field_validator("comment")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("комментарий оператора не должен быть пустым")
        return stripped


class FieldError(BaseModel):
    field: str
    location: Literal["body", "query", "path", "header"]
    code: str
    message: str


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, JsonValue]


class Error(BaseModel):
    """Единый формат ошибки для всех ответов 4xx и 5xx."""

    error: ErrorBody
