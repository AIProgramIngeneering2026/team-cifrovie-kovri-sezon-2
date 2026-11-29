from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue

from app.domain.job import Job, JobStatus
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
