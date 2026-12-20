import logging
from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass

# Correlation ID в журнале — docs/api/openapi.yaml, раздел «Correlation ID».


@dataclass
class Correlation:
    """Чей это код: запрос (request_id) и, если известна, задача, к которой он относится."""

    request_id: str | None
    job_id: str | None = None


_current: ContextVar[Correlation | None] = ContextVar("correlation", default=None)


def bind(request_id: str | None) -> Token[Correlation | None]:
    """Начать обработку запроса или сообщения очереди с этим correlation ID."""
    return _current.set(Correlation(request_id))


def reset(token: Token[Correlation | None]) -> None:
    _current.reset(token)


def current() -> Correlation | None:
    return _current.get()


def current_request_id() -> str | None:
    correlation = _current.get()
    return correlation.request_id if correlation is not None else None


def bind_job(job_id: object) -> None:
    """Отметить, что текущий запрос относится к задаче job_id (попадёт в http.request)."""
    correlation = _current.get()
    if correlation is not None:
        correlation.job_id = str(job_id)


# Пишут адреса со строкой запроса или параметры SQL — в них могут быть секреты; вместо адресов — http.request.
_QUIET_LOGGERS: tuple[str, ...] = (
    "httpx",
    "httpcore",
    "uvicorn.access",
    # Драйверы БД на DEBUG пишут SQL вместе со значениями параметров — данными пользователя.
    "aiosqlite",
    "asyncpg",
    "sqlalchemy.engine",
)


def install() -> None:
    """Каждая запись журнала получает request_id текущего запроса; шумные логгеры с адресами — молчат."""
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_adds_request_id", False):
        return
    logging.setLogRecordFactory(_with_request_id(previous))


def _with_request_id(
    previous: Callable[..., logging.LogRecord],
) -> Callable[..., logging.LogRecord]:
    def factory(*args: object, **kwargs: object) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        request_id = current_request_id()
        if request_id is not None:
            record.request_id = request_id
        return record

    factory._adds_request_id = True  # pyright: ignore[reportFunctionMemberAccess]
    return factory
