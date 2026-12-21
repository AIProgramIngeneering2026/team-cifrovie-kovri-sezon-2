from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api.schemas import (
    ProposalDecisionRequest,
    ProposalOut,
    Task,
    TaskCreate,
    TaskPage,
)
from app.correlation import bind_job
from app.domain.job import JobStatus
from app.services.jobs import JobService
from app.services.proposals import ProposalService

router = APIRouter(prefix="/api/tasks")
proposals_router = APIRouter(prefix="/api/proposals")


def get_service(request: Request) -> JobService:
    return cast(JobService, request.app.state.jobs)


def get_proposals(request: Request) -> ProposalService:
    return cast(ProposalService, request.app.state.proposals)


def current_user(request: Request) -> UUID:
    """Пользователь запроса. Аутентификации пока нет — все запросы от одного пользователя."""
    return cast(UUID, request.app.state.default_user_id)


Service = Annotated[JobService, Depends(get_service)]
Proposals = Annotated[ProposalService, Depends(get_proposals)]
User = Annotated[UUID, Depends(current_user)]


@router.get("", operation_id="listTasks")
async def list_tasks(
    service: Service,
    user: User,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    status: JobStatus | None = None,
    schedule_id: UUID | None = None,
) -> TaskPage:
    page = await service.list(
        user, status=status, schedule_id=schedule_id, limit=limit, offset=offset
    )
    return TaskPage.from_page(page, limit, offset)


@router.post("", operation_id="createTask", status_code=201)
async def create_task(
    body: TaskCreate,
    service: Service,
    user: User,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=1, max_length=255)
    ],
) -> JSONResponse:
    job, created = await service.create(
        user, idempotency_key, body.name, body.type, body.params
    )
    bind_job(job.id)
    task = Task.from_job(job).model_dump(mode="json")
    if not created:
        return JSONResponse(task, status_code=200)
    return JSONResponse(
        task, status_code=201, headers={"Location": f"/api/tasks/{job.id}"}
    )


@router.get("/_liveness", operation_id="liveness", include_in_schema=False)
async def liveness(request: Request) -> JSONResponse:
    """liveness-check: всегда готов, не зависит от состояния БД.

    Возвращает:
        - 200 {"status": "ok"} — сервис жив
    """
    return JSONResponse({"status": "ok", "message": "service is alive"})


@router.get("/_readiness", operation_id="readiness", include_in_schema=False)
async def readiness(request: Request) -> JSONResponse:
    """readiness-check: готовность к приёму работы.

    Проверяет доступность базы данных.

    Возвращает:
        - 200 {"status": "ready"} — БД доступна, сервис готов к работе
        - 503 {"status": "not_ready"} — БД недоступна (выброшена любая ошибка)
    """
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        return JSONResponse(
            {"status": "not_ready", "message": "engine not initialized"},
            status_code=503,
        )
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
        return JSONResponse({"status": "ready", "message": "service is ready"})
    except Exception:
        return JSONResponse(
            {"status": "not_ready", "message": "database is unavailable"},
            status_code=503,
        )


@router.get("/{task_id}", operation_id="getTask")
async def get_task(task_id: UUID, service: Service, user: User) -> Task:
    bind_job(task_id)
    return Task.from_job(await service.get(user, task_id))


@router.delete("/{task_id}", operation_id="deleteTask", status_code=204)
async def delete_task(task_id: UUID, service: Service, user: User) -> Response:
    bind_job(task_id)
    await service.delete(user, task_id)
    return Response(status_code=204)


@router.post("/{task_id}/cancel", operation_id="cancelTask")
async def cancel_task(task_id: UUID, service: Service, user: User) -> Task:
    bind_job(task_id)
    return Task.from_job(await service.cancel(user, task_id))


@router.post("/{task_id}/retry", operation_id="retryTask")
async def retry_task(task_id: UUID, service: Service, user: User) -> Task:
    bind_job(task_id)
    return Task.from_job(await service.retry(user, task_id))


@router.post("/{task_id}/proposal", operation_id="requestTaskProposal")
async def request_task_proposal(
    task_id: UUID, service: Proposals, user: User
) -> JSONResponse:
    bind_job(task_id)
    analysis = await service.request(user, task_id)
    body = ProposalOut.from_proposal(analysis.proposal).model_dump(mode="json")
    return JSONResponse(body, status_code=201 if analysis.created else 200)


@router.get("/{task_id}/proposal", operation_id="getTaskProposal")
async def get_task_proposal(
    task_id: UUID,
    service: Proposals,
    user: User,
    attempt: Annotated[int | None, Query(ge=1)] = None,
) -> ProposalOut:
    bind_job(task_id)
    return ProposalOut.from_proposal(await service.get(user, task_id, attempt))


@proposals_router.post("/{proposal_id}/decision", operation_id="decideProposal")
async def decide_proposal(
    proposal_id: UUID, body: ProposalDecisionRequest, service: Proposals, user: User
) -> ProposalOut:
    proposal = await service.decide(user, proposal_id, body.choice, body.comment)
    bind_job(proposal.job_id)
    return ProposalOut.from_proposal(proposal)
