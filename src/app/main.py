import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import cache
from pathlib import Path
from typing import Any, cast

import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.errors import (
    REQUEST_ID_HEADER,
    register_error_handlers,
    unavailable_response,
)
from app.api.routes import router
from app.dispatcher import Dispatcher
from app.domain.tool import HttpAdapter
from app.infrastructure.db import create_engine
from app.infrastructure.http import HttpxAdapter
from app.infrastructure.queue import InProcessQueue
from app.logs import configure_logging
from app.registry import Registry
from app.repositories.sql import SqlUnitOfWork
from app.services.jobs import JobService, WorkerTasks, recover_unfinished
from app.settings import Settings
from app.tools.asleep import AsleepTool
from app.tools.fetch import FetchTool

logger = logging.getLogger(__name__)

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "docs" / "api" / "openapi.yaml"


@cache
def load_contract() -> dict[str, Any]:  # pyright: ignore[reportExplicitAny]
    """Контракт API — docs/api/openapi.yaml; его же показывает /docs."""
    with CONTRACT_PATH.open(encoding="utf-8") as f:
        return cast(dict[str, Any], yaml.safe_load(f))  # pyright: ignore[reportExplicitAny]


def default_registry() -> Registry:
    return Registry([AsleepTool(), FetchTool()])


class RequestIdMiddleware:
    """X-Request-ID в каждом ответе: из запроса или новый (correlation ID в openapi.yaml)."""

    def __init__(self, app: ASGIApp) -> None:
        self._app: ASGIApp = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        incoming = dict(scope["headers"]).get(REQUEST_ID_HEADER.lower().encode())
        request_id = incoming.decode("latin-1")[:200] if incoming else str(uuid.uuid4())
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != REQUEST_ID_HEADER.lower().encode()
                ]
                headers.append(
                    (REQUEST_ID_HEADER.encode(), request_id.encode("latin-1"))
                )
                message["headers"] = headers
            await send(message)

        await self._app(scope, receive, send_with_id)


def create_app(
    settings: Settings | None = None,
    *,
    registry: Registry | None = None,
    http: HttpAdapter | None = None,
) -> FastAPI:
    settings = settings or Settings()
    registry = registry or default_registry()
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings.database_url)
        adapter = http or HttpxAdapter()

        def uow() -> SqlUnitOfWork:
            return SqlUnitOfWork(engine)

        dispatcher = Dispatcher(
            WorkerTasks(uow), registry, adapter, settings.max_attempts
        )
        queue = InProcessQueue(dispatcher.dispatch)
        app.state.queue = queue
        app.state.jobs = JobService(uow, registry, queue)
        app.state.default_user_id = settings.default_user_id

        app.state.engine = engine
        recovered = await recover_unfinished(uow, queue.enqueue, settings.max_attempts)
        if recovered:
            logger.info(
                "Снова поставлено в очередь незавершённых заданий: %s", recovered
            )
        try:
            yield
        finally:
            await queue.close()
            if isinstance(adapter, HttpxAdapter) and http is None:
                await adapter.aclose()
            await engine.dispose()

    app = FastAPI(
        title="Сервис асинхронного выполнения заданий",
        lifespan=lifespan,
        redoc_url=None,
    )
    # /docs и /openapi.json показывают контракт из репозитория, а не схему, выведенную из кода.
    app.openapi = load_contract  # pyright: ignore[reportAttributeAccessIssue]
    app.add_middleware(RequestIdMiddleware)
    register_error_handlers(app)

    @app.exception_handler(OperationalError)
    async def _db_unavailable(request: Request, exc: OperationalError) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        logger.exception("База данных недоступна")
        return unavailable_response(request)

    app.include_router(router)
    return app


app = create_app()
