import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from app import correlation
from app.dispatcher import RetryAttempt

logger = logging.getLogger(__name__)

type Dispatch = Callable[[str, int], Awaitable[None]]


class InProcessQueue:
    """Очередь в процессе приложения: каждое сообщение — asyncio-задача, которая вызывает Dispatcher.

    Временная замена ARQ + Redis (ADR-0002) с теми же правилами: попытки нумеруются с 1,
    RetryAttempt и сбой обработки — новая попытка; после max_attempts Dispatcher сам
    переводит задание в failed. Сообщения не переживают перезапуск — при старте их заново
    ставит recover_unfinished.
    """

    def __init__(self, dispatch: Dispatch, *, retry_delay: float = 1.0) -> None:
        self._dispatch: Dispatch = dispatch
        self._retry_delay: float = retry_delay
        self._running: dict[UUID, set[asyncio.Task[None]]] = {}

    async def enqueue(self, job_id: UUID, attempt: int = 1, delay: float = 0.0) -> None:
        # Correlation ID запроса, поставившего задание, едет вместе с сообщением (openapi.yaml).
        request_id = correlation.current_request_id()
        task = asyncio.create_task(self._run(job_id, attempt, delay, request_id))
        tasks = self._running.setdefault(job_id, set())
        tasks.add(task)
        task.add_done_callback(lambda t: self._forget(job_id, t))

    def abort(self, job_id: UUID) -> None:
        for task in self._running.get(job_id, set()).copy():
            _ = task.cancel()

    async def join(self) -> None:
        """Дождаться всех сообщений, в том числе поставленных во время ожидания (для тестов)."""
        while tasks := [t for ts in self._running.values() for t in ts]:
            _ = await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        for tasks in list(self._running.values()):
            for task in tasks:
                _ = task.cancel()
        await self.join()

    def _forget(self, job_id: UUID, task: asyncio.Task[None]) -> None:
        tasks = self._running.get(job_id)
        if tasks is not None:
            tasks.discard(task)
            if not tasks:
                del self._running[job_id]

    async def _run(
        self, job_id: UUID, attempt: int, delay: float, request_id: str | None
    ) -> None:
        _ = correlation.bind(request_id)  # контекст задачи — свой, сбрасывать не нужно
        if delay > 0:
            await asyncio.sleep(delay)
        while True:
            try:
                await self._dispatch(str(job_id), attempt)
                return
            except RetryAttempt:
                pass
            except asyncio.CancelledError:
                logger.info("job %s: выполнение прервано", job_id)
                raise
            except Exception:
                logger.exception("job %s: сбой обработки попытки %s", job_id, attempt)
                await asyncio.sleep(self._retry_delay)
            attempt += 1
