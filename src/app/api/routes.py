from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from app.api.schemas import Task, TaskCreate, TaskPage
from app.correlation import bind_job
from app.domain.job import JobStatus
from app.services.jobs import JobService

router = APIRouter(prefix="/api/tasks")


def get_service(request: Request) -> JobService:
    return cast(JobService, request.app.state.jobs)


def current_user(request: Request) -> UUID:
    """Пользователь запроса. Аутентификации пока нет — все запросы от одного пользователя."""
    return cast(UUID, request.app.state.default_user_id)


Service = Annotated[JobService, Depends(get_service)]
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
