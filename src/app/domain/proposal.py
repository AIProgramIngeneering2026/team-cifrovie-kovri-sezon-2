import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, ClassVar, Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    RootModel,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)
from pydantic_core import ErrorDetails

from app.domain.job import Job, JobStatus

# Контракт — docs/proposal-contract.md. Анализ поддержан только для этой операции.
ANALYZED_OPERATION = "fetch"
ANALYZABLE_STATUSES = frozenset({JobStatus.FINISHED, JobStatus.FAILED})
MAX_TEXT = 2000
MAX_EVIDENCE = 20


class ProposalAction(StrEnum):
    """Закрытый перечень рекомендаций (proposal-contract.md, §2)."""

    RETRY_FAILED_URLS = "retry_failed_urls"
    CHECK_UPSTREAM_SERVICE = "check_upstream_service"
    CHECK_RESPONSE_CONTRACT = "check_response_contract"
    MANUAL_REVIEW = "manual_review"
    NO_ACTION = "no_action"


class ProposalStatus(StrEnum):
    PENDING_DECISION = "pending_decision"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class DecisionChoice(StrEnum):
    ACCEPT = "accept"
    REJECT = "reject"


_CLOSED: ConfigDict = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------- вход агента


class ProposalFetchItem(BaseModel):
    model_config: ClassVar[ConfigDict] = _CLOSED

    url: str
    ok: bool
    status_code: int | None
    content_type: str | None
    error_code: str | None


class ProposalJobError(BaseModel):
    model_config: ClassVar[ConfigDict] = _CLOSED

    code: str


class ProposalAgentInput(BaseModel):
    """Разрешённый контекст: только эти поля завершённой попытки fetch видит агент."""

    model_config: ClassVar[ConfigDict] = _CLOSED

    job_id: str
    operation: Literal["fetch"]
    status: Literal["finished", "failed"]
    attempt: int = Field(ge=1)
    finished_at: str
    result: list[ProposalFetchItem] | None
    error: ProposalJobError | None


class AnalysisUnavailable(Exception):
    """Задание нельзя анализировать: агент не вызывается."""


class TaskNotFinished(AnalysisUnavailable):
    """created, running, cancelled; в API — 409 task_not_finished."""

    code: str = "task_not_finished"

    def __init__(self, job_id: UUID, status: JobStatus) -> None:
        super().__init__("Анализ доступен только для завершённой попытки задания")
        self.job_id: UUID = job_id
        self.status: JobStatus = status


class UnsupportedOperation(AnalysisUnavailable):
    """Тип задания не fetch; в API — 422 unsupported_operation."""

    code: str = "unsupported_operation"

    def __init__(self, job_id: UUID, type_: str) -> None:
        super().__init__("Анализ предложения поддержан только для операции fetch")
        self.job_id: UUID = job_id
        self.type: str = type_


def ensure_analyzable(job: Job) -> None:
    """Проверка состояния до вызова агента: тип fetch и завершённая попытка."""
    if job.type != ANALYZED_OPERATION:
        raise UnsupportedOperation(job.id, job.type)
    if job.status not in ANALYZABLE_STATUSES or job.finished_at is None:
        raise TaskNotFinished(job.id, job.status)


def build_context(job: Job) -> ProposalAgentInput:
    """Контекст по белому списку: без name, params, тел ответов, текстов ошибок и секретов в URL."""
    ensure_analyzable(job)
    assert job.finished_at is not None
    result: list[ProposalFetchItem] | None = None
    error: ProposalJobError | None = None
    if job.status is JobStatus.FINISHED:
        items = job.result if isinstance(job.result, list) else []
        result = [_fetch_item(item) for item in items[:MAX_EVIDENCE]]  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    else:
        code = (job.error or {}).get("code")
        error = ProposalJobError(
            code=code if isinstance(code, str) else "internal_error"
        )
    return ProposalAgentInput(
        job_id=str(job.id),
        operation="fetch",
        status="finished" if job.status is JobStatus.FINISHED else "failed",
        attempt=job.attempt,
        finished_at=job.finished_at.astimezone(UTC).isoformat(),
        result=result,
        error=error,
    )


def _fetch_item(raw: object) -> ProposalFetchItem:
    item: dict[str, object] = raw if isinstance(raw, dict) else {}  # pyright: ignore[reportUnknownVariableType]
    error = item.get("error")
    error_code = error.get("code") if isinstance(error, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    status_code = item.get("status_code")
    content_type = item.get("content_type")
    return ProposalFetchItem(
        url=clean_url(str(item.get("url", ""))),
        ok=item.get("ok") is True,
        status_code=status_code if isinstance(status_code, int) else None,
        content_type=_media_type(content_type)
        if isinstance(content_type, str)
        else None,
        error_code=error_code if isinstance(error_code, str) else None,
    )


def clean_url(url: str) -> str:
    """Схема, хост, порт и путь: userinfo, query и fragment могут нести токены."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _media_type(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


# ---------------------------------------------------------------- ответ агента


type EvidenceValue = StrictStr | StrictBool | StrictInt | StrictFloat


class Evidence(BaseModel):
    model_config: ClassVar[ConfigDict] = _CLOSED

    field: str = Field(min_length=1, max_length=200)
    value: EvidenceValue


class ProposalAgentAdvice(BaseModel):
    """Ответ агента после проверки схемы: ровно четыре поля, лишние — отказ."""

    model_config: ClassVar[ConfigDict] = _CLOSED

    action: ProposalAction
    reason: Annotated[str, Field(min_length=1, max_length=MAX_TEXT)]
    evidence: list[Evidence] = Field(min_length=1, max_length=MAX_EVIDENCE)
    confidence: float = Field(ge=0, le=1, strict=True)

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("обоснование не должно быть пустым")
        return stripped


class AgentAnswer(RootModel[dict[str, JsonValue]]):
    """Сырой ответ Tool агента: недоверенные данные, проверяются parse_advice."""


class InvalidAdvice(Exception):
    """Ответ агента не прошёл проверку; reason — машинный код причины для журнала."""

    def __init__(self, reason: str, fields: tuple[str, ...] = ()) -> None:
        super().__init__(f"Ответ агента отклонён: {reason}")
        self.reason: str = reason
        self.fields: tuple[str, ...] = fields


# Код причины отказа по полю ответа: попадает в журнал вместо значений.
_FIELD_REASONS: dict[str, str] = {
    "action": "unknown_action",
    "confidence": "confidence_out_of_range",
    "reason": "empty_reason",
    "evidence": "invalid_evidence",
}


def parse_advice(raw: object, context: ProposalAgentInput) -> ProposalAgentAdvice:
    """Схема, перечень действий, обоснование, диапазон уверенности и каждый факт evidence."""
    if not isinstance(raw, dict):
        raise InvalidAdvice("invalid_schema")
    try:
        advice = ProposalAgentAdvice.model_validate(raw)
    except ValidationError as exc:
        raise _invalid(exc.errors()) from None
    facts = flatten(context)
    for i, item in enumerate(advice.evidence):
        if item.field not in facts:
            raise InvalidAdvice("unknown_evidence_field", (f"evidence[{i}].field",))
        expected = facts[item.field]
        # Строгое сравнение: true и 1, 503 и 503.0 — разные факты.
        if type(expected) is not type(item.value) or expected != item.value:
            raise InvalidAdvice("evidence_mismatch", (f"evidence[{i}].value",))
    return advice


def _invalid(errors: list[ErrorDetails]) -> InvalidAdvice:
    fields = tuple(".".join(str(p) for p in e["loc"]) for e in errors)
    # Попытка записать решение или статус лишним полем — главная причина, даже рядом с другими.
    if any(e["type"] == "extra_forbidden" for e in errors):
        return InvalidAdvice("forbidden_field", fields)
    head = str(errors[0]["loc"][0]) if errors and errors[0]["loc"] else ""
    return InvalidAdvice(_FIELD_REASONS.get(head, "invalid_schema"), fields)


_INDEX = re.compile(r"\[(\d+)\]")


def flatten(context: ProposalAgentInput) -> dict[str, str | bool | int | float]:
    """Скалярные поля контекста по путям evidence: status, error.code, result[1].status_code."""
    facts: dict[str, str | bool | int | float] = {}

    def walk(prefix: str, value: object) -> None:
        if isinstance(value, dict):
            for key, inner in value.items():  # pyright: ignore[reportUnknownVariableType]
                walk(f"{prefix}.{key}" if prefix else str(key), inner)  # pyright: ignore[reportUnknownArgumentType]
        elif isinstance(value, list):
            for i, inner in enumerate(value):  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
                walk(f"{prefix}[{i}]", inner)
        elif isinstance(value, str | bool | int | float):
            facts[prefix] = value

    walk("", context.model_dump(mode="json"))
    return facts


# ---------------------------------------------------------------- предложение и решение


def _now() -> datetime:
    return datetime.now(UTC)


class ProposalAlreadyDecided(Exception):
    """Решение уже сохранено с другим выбором или комментарием; в API — 409."""

    code: str = "proposal_already_decided"

    def __init__(self, proposal_id: UUID) -> None:
        super().__init__("Решение по предложению уже принято")
        self.proposal_id: UUID = proposal_id


@dataclass(frozen=True)
class Decision:
    """Решение оператора: хранится отдельно от ответа агента."""

    choice: DecisionChoice
    comment: str
    decided_at: datetime


@dataclass
class Proposal:
    """Проверенный совет агента по одной завершённой попытке задания."""

    job_id: UUID
    attempt: int
    action: ProposalAction
    reason: str
    evidence: list[dict[str, JsonValue]]
    confidence: float
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=_now)
    decision: Decision | None = None

    @classmethod
    def from_advice(
        cls, advice: ProposalAgentAdvice, context: ProposalAgentInput
    ) -> Proposal:
        return cls(
            job_id=UUID(context.job_id),
            attempt=context.attempt,
            action=advice.action,
            reason=advice.reason,
            evidence=[e.model_dump(mode="json") for e in advice.evidence],
            confidence=advice.confidence,
        )

    @property
    def status(self) -> ProposalStatus:
        # Даже при confidence = 1 совет ждёт человека: статус меняет только решение.
        if self.decision is None:
            return ProposalStatus.PENDING_DECISION
        if self.decision.choice is DecisionChoice.ACCEPT:
            return ProposalStatus.ACCEPTED
        return ProposalStatus.REJECTED

    def decide(
        self, choice: DecisionChoice, comment: str, at: datetime | None = None
    ) -> bool:
        """Записать решение; True — новое. Тот же повтор — False, другое — ProposalAlreadyDecided."""
        comment = comment.strip()
        if not comment:
            raise ValueError("комментарий оператора обязателен")
        if self.decision is not None:
            if self.decision.choice is choice and self.decision.comment == comment:
                return False
            raise ProposalAlreadyDecided(self.id)
        self.decision = Decision(
            choice=choice, comment=comment, decided_at=at or _now()
        )
        return True
