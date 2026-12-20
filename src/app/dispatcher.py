import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from pydantic import BaseModel, ValidationError

from app.domain.tool import HttpAdapter, ToolError
from app.registry import Registry, UnknownToolError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobToRun:
    """Что Dispatcher знает о задании: тип, сохранённые параметры и номер попытки."""

    id: str
    type: str
    params: Mapping[str, object]
    # Сквозной номер попытки от Job (Job.start_attempt): с ним сообщается итог.
    attempt: int


class TaskService(Protocol):
    """Смена статуса задания — только через TaskService → JobLifecycle (architecture §2).

    Недопустимый переход TaskService отклоняет сам, без исключения: например, finish после
    отмены оставляет задание в cancelled, а результат отбрасывается (job-lifecycle.md).
    """

    async def start(
        self, job_id: str, attempt: int, lease: timedelta
    ) -> JobToRun | None:
        """Начать попытку attempt на срок lease (Job.start_attempt).

        None — запускать нельзя: задание отменено, завершено, удалено или предыдущая
        попытка ещё может работать.
        """
        ...

    async def finish(self, job_id: str, result: object, attempt: int) -> None:
        """Итог попытки attempt; итог устаревшей попытки Job отклоняет (StaleAttempt)."""
        ...

    async def fail(
        self, job_id: str, error: Mapping[str, object], attempt: int | None
    ) -> None:
        """attempt=None — итог текущей попытки, которая сама не ответила (worker_lost)."""
        ...

    async def release(self, job_id: str, attempt: int) -> None:
        """Попытка attempt закончилась без итога — освободить её срок (Job.release_attempt)."""
        ...


class RetryAttempt(Exception):
    """Попытка не удалась, но попытки ещё есть: очередь повторит задание внутри running."""


@dataclass(frozen=True)
class _RunContext:
    job_id: str
    attempt: int
    http: HttpAdapter


class Dispatcher:
    """Выполняет задание из очереди: статус → Tool из Registry → исход (architecture §3)."""

    def __init__(
        self,
        tasks: TaskService,
        registry: Registry,
        http: HttpAdapter,
        max_attempts: int,
    ) -> None:
        self._tasks: TaskService = tasks
        self._registry: Registry = registry
        self._http: HttpAdapter = http
        self._max_attempts: int = max_attempts

    async def dispatch(self, job_id: str, attempt: int) -> None:
        """Обработать сообщение очереди; attempt — номер попытки ARQ, начиная с 1.

        asyncio.CancelledError (отмена задания) не перехватывается: статус cancelled
        уже записан до прерывания (ADR-0002). События попытки — docs/logging.md.
        """
        if attempt > self._max_attempts:
            # Предыдущая попытка не вернулась: воркер упал во время выполнения.
            await self._fail(
                job_id,
                None,
                "worker_lost",
                "Воркер аварийно завершился, попытки исчерпаны",
            )
            _job_event(
                logging.WARNING,
                "job.failed",
                "Попытки задания исчерпаны: воркер не вернулся",
                job_id,
                None,
                attempt,
                outcome="failed",
                error_code="worker_lost",
            )
            return

        job = await self._tasks.start(job_id, attempt, self._attempt_lease())
        if job is None:
            _job_event(
                logging.INFO,
                "job.skipped",
                "Попытка не начата: статус задания не допускает выполнения",
                job_id,
                None,
                attempt,
            )
            return

        events = _AttemptEvents(job_id, job.type, attempt)
        events.started()
        try:
            await self._run(job, attempt, events)
        except asyncio.CancelledError:
            events.cancelled()
            raise

    async def _run(self, job: JobToRun, attempt: int, events: _AttemptEvents) -> None:
        job_id = job.id
        try:
            tool = self._registry.get(job.type)
        except UnknownToolError as exc:
            await self._fail(
                job_id,
                job.attempt,
                exc.code,
                "Тип операции не поддерживается",
                {"type": job.type},
            )
            events.failed(exc.code)
            return

        try:
            params = tool.params_model.model_validate(job.params)
        except ValidationError as exc:
            fields = [".".join(str(p) for p in e["loc"]) for e in exc.errors()]
            await self._fail(
                job_id,
                job.attempt,
                "invalid_params",
                "Сохранённые параметры не подходят под схему",
                {"fields": fields},
            )
            events.failed("invalid_params")
            return

        ctx = _RunContext(job_id=job_id, attempt=attempt, http=self._http)
        try:
            async with asyncio.timeout(tool.timeout_for(params)):
                result: BaseModel = await tool.run(params, ctx)
        except TimeoutError:
            if attempt < self._max_attempts:
                events.retry("timeout")
                # Tool уже прерван — следующую попытку не нужно ждать до конца срока.
                await self._release(job_id, job.attempt)
                raise RetryAttempt from None
            await self._fail(
                job_id,
                job.attempt,
                "timeout",
                "Превышено время выполнения, попытки исчерпаны",
            )
            events.failed("timeout")
            return
        except ToolError as exc:
            await self._tasks.fail(job_id, exc.to_dict(), job.attempt)
            events.failed(exc.code)
            return
        except Exception:
            logger.exception("job %s: непредвиденная ошибка Tool %s", job_id, job.type)
            await self._fail(
                job_id, job.attempt, "internal_error", "Внутренняя ошибка исполнителя"
            )
            events.failed("internal_error")
            return

        try:
            await self._tasks.finish(
                job_id, result.model_dump(mode="json"), job.attempt
            )
        except Exception:
            # Итог не записан (например, БД недоступна): очередь повторит попытку, а Tool
            # уже не работает — срок попытки освобождаем, если хранилище это позволит.
            events.retry("result_not_saved")
            await self._release(job_id, job.attempt)
            raise
        events.finished()

    async def _release(self, job_id: str, attempt: int) -> None:
        try:
            await self._tasks.release(job_id, attempt)
        except Exception:
            # Не удалось — следующая попытка дождётся конца срока, как при падении воркера.
            logger.warning(
                "job %s: не удалось освободить срок попытки %s", job_id, attempt
            )

    def _attempt_lease(self) -> timedelta:
        """Дольше самого большого timeout_seconds попытка не живёт: run прерывается по timeout_for."""
        timeouts = [
            self._registry.get(t).timeout_seconds for t in self._registry.types()
        ]
        return timedelta(seconds=max(timeouts, default=0))

    async def _fail(
        self,
        job_id: str,
        attempt: int | None,
        code: str,
        message: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        error = ToolError(code, message, dict(details or {})).to_dict()
        await self._tasks.fail(job_id, error, attempt)


def _job_event(
    level: int,
    event: str,
    message: str,
    job_id: str,
    operation: str | None,
    attempt: int,
    **fields: object,
) -> None:
    logger.log(
        level,
        message,
        extra={
            "event": event,
            "job_id": job_id,
            "operation": operation,
            "attempt": attempt,
            **fields,
        },
    )


class _AttemptEvents:
    """События одной начатой попытки: job.started и ровно одно событие завершения."""

    def __init__(self, job_id: str, operation: str, attempt: int) -> None:
        self._job_id: str = job_id
        self._operation: str = operation
        self._attempt: int = attempt
        self._started_at: float = time.monotonic()

    def started(self) -> None:
        self._emit(logging.INFO, "job.started", "Попытка задания начата")

    def finished(self) -> None:
        self._end(
            logging.INFO,
            "job.finished",
            "Попытка задания завершена успешно",
            "finished",
        )

    def failed(self, error_code: str) -> None:
        self._end(
            logging.WARNING,
            "job.failed",
            "Задание завершилось отказом",
            "failed",
            error_code,
        )

    def retry(self, error_code: str) -> None:
        self._end(
            logging.WARNING,
            "job.retry",
            "Попытка не дала итога, будет повтор",
            "retry",
            error_code,
        )

    def cancelled(self) -> None:
        self._end(
            logging.INFO, "job.cancelled", "Выполнение прервано отменой", "cancelled"
        )

    def _end(
        self,
        level: int,
        event: str,
        message: str,
        outcome: str,
        error_code: str | None = None,
    ) -> None:
        fields: dict[str, object] = {
            "outcome": outcome,
            "duration_ms": round((time.monotonic() - self._started_at) * 1000),
        }
        if error_code is not None:
            fields["error_code"] = error_code
        self._emit(level, event, message, **fields)

    def _emit(self, level: int, event: str, message: str, **fields: object) -> None:
        _job_event(
            level,
            event,
            message,
            self._job_id,
            self._operation,
            self._attempt,
            **fields,
        )
