import logging
from collections.abc import Mapping, Sequence
from typing import cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import JsonValue
from pydantic_core import ErrorDetails
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.schemas import Error, ErrorBody
from app.domain.job import InvalidTransition, JobActive
from app.domain.proposal import (
    ProposalAlreadyDecided,
    TaskNotFinished,
    UnsupportedOperation,
)
from app.services.jobs import (
    IdempotencyKeyMismatch,
    IdempotencyKeyUsed,
    JobNotFound,
    ServiceUnavailable,
)
from app.services.proposals import ProposalNotFound, ProposalRejected, UnknownProposal
from app.services.validation import (
    FieldIssue,
    Location,
    ValidationFailed,
    issues_from_pydantic,
)

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"
_LOCATIONS: frozenset[str] = frozenset({"body", "query", "path", "header"})


def error_response(
    request: Request,
    status: int,
    code: str,
    message: str,
    details: Mapping[str, JsonValue] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    body = Error(
        error=ErrorBody(code=code, message=message, details=dict(details or {}))
    )
    all_headers = dict(headers or {})
    request_id = getattr(request.state, "request_id", None)
    if isinstance(request_id, str):
        all_headers[REQUEST_ID_HEADER] = request_id
    return JSONResponse(
        body.model_dump(mode="json"), status_code=status, headers=all_headers
    )


def _validation(request: Request, fields: Sequence[FieldIssue]) -> JSONResponse:
    return error_response(
        request,
        422,
        ValidationFailed.code,
        "Параметры запроса не прошли проверку",
        {
            "fields": [
                {
                    "field": f.field,
                    "location": f.location,
                    "code": f.code,
                    "message": f.message,
                }
                for f in fields
            ]
        },
    )


def _request_issues(errors: Sequence[ErrorDetails]) -> list[FieldIssue]:
    issues: list[FieldIssue] = []
    for error in errors:
        loc = error["loc"]
        where = str(loc[0]) if loc else "body"
        location = cast(Location, where if where in _LOCATIONS else "body")
        rest: ErrorDetails = {**error, "loc": tuple(loc[1:])}
        if error["type"] == "json_invalid":
            rest["loc"] = ()
        issues.extend(issues_from_pydantic([rest], location))
    return issues


def register_error_handlers(app: FastAPI) -> None:
    """Любая ошибка — тело Error с кодом по смыслу; трассы, пути и SQL остаются только в логах."""

    @app.exception_handler(RequestValidationError)
    async def _request_invalid(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        errors = cast(Sequence[ErrorDetails], exc.errors())
        return _validation(request, _request_issues(errors))

    @app.exception_handler(ValidationFailed)
    async def _invalid(request: Request, exc: ValidationFailed) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return _validation(request, exc.fields)

    @app.exception_handler(JobNotFound)
    async def _not_found(request: Request, exc: JobNotFound) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return error_response(
            request, 404, exc.code, "Задание не найдено", {"task_id": str(exc.job_id)}
        )

    @app.exception_handler(InvalidTransition)
    async def _transition(request: Request, exc: InvalidTransition) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        details: dict[str, JsonValue] = {
            "task_id": str(exc.job_id),
            "status": exc.status.value,
            "action": exc.action.value,
        }
        return error_response(request, 409, exc.code, str(exc), details)

    @app.exception_handler(JobActive)
    async def _active(request: Request, exc: JobActive) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        details: dict[str, JsonValue] = {
            "task_id": str(exc.job_id),
            "status": exc.status.value,
        }
        return error_response(request, 409, exc.code, str(exc), details)

    @app.exception_handler(IdempotencyKeyUsed)
    async def _key_used(request: Request, exc: IdempotencyKeyUsed) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return error_response(
            request, 409, exc.code, str(exc), {"idempotency_key": exc.key}
        )

    @app.exception_handler(IdempotencyKeyMismatch)
    async def _key_mismatch(
        request: Request, exc: IdempotencyKeyMismatch
    ) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return error_response(
            request, 422, exc.code, str(exc), {"idempotency_key": exc.key}
        )

    @app.exception_handler(ServiceUnavailable)
    async def _unavailable(request: Request, exc: ServiceUnavailable) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return unavailable_response(request)

    @app.exception_handler(TaskNotFinished)
    async def _not_finished(request: Request, exc: TaskNotFinished) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        details: dict[str, JsonValue] = {
            "task_id": str(exc.job_id),
            "status": exc.status.value,
        }
        return error_response(request, 409, exc.code, str(exc), details)

    @app.exception_handler(UnsupportedOperation)
    async def _unsupported(request: Request, exc: UnsupportedOperation) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        details: dict[str, JsonValue] = {"task_id": str(exc.job_id), "type": exc.type}
        return error_response(request, 422, exc.code, str(exc), details)

    @app.exception_handler(ProposalNotFound)
    async def _no_proposal(request: Request, exc: ProposalNotFound) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        details: dict[str, JsonValue] = {
            "task_id": str(exc.job_id),
            "attempt": exc.attempt,
        }
        return error_response(request, 404, exc.code, str(exc), details)

    @app.exception_handler(UnknownProposal)
    async def _unknown_proposal(request: Request, exc: UnknownProposal) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return error_response(
            request, 404, exc.code, str(exc), {"proposal_id": str(exc.proposal_id)}
        )

    @app.exception_handler(ProposalRejected)
    async def _rejected(request: Request, exc: ProposalRejected) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        status = 504 if exc.code == "proposal_timeout" else 502
        details: dict[str, JsonValue] = {
            "task_id": str(exc.job_id),
            "attempt": exc.attempt,
        }
        return error_response(request, status, exc.code, str(exc), details)

    @app.exception_handler(ProposalAlreadyDecided)
    async def _decided(request: Request, exc: ProposalAlreadyDecided) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return error_response(
            request, 409, exc.code, str(exc), {"proposal_id": str(exc.proposal_id)}
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        if exc.status_code == 404:
            return error_response(request, 404, "not_found", "Ресурс не найден")
        if exc.status_code == 405:
            return error_response(
                request,
                405,
                "method_not_allowed",
                "Метод не поддерживается для этого адреса",
            )
        if exc.status_code < 500:
            return error_response(
                request, exc.status_code, "validation_error", "Некорректный запрос"
            )
        return internal_response(request)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        logger.exception(
            "Необработанная ошибка запроса %s %s", request.method, request.url.path
        )
        return internal_response(request)


def unavailable_response(request: Request) -> JSONResponse:
    return error_response(
        request,
        503,
        ServiceUnavailable.code,
        "Сервис временно недоступен, повторите запрос позже",
        headers={"Retry-After": "5"},
    )


def internal_response(request: Request) -> JSONResponse:
    return error_response(request, 500, "internal_error", "Внутренняя ошибка сервера")
