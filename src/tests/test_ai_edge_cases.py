# Крайние случаи, найденные ИИ (docs/ai-edge-cases.md); номер находки — в комментарии к тесту.
import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import ClassVar, override
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.dispatcher import Dispatcher
from app.domain.job import InvalidTransition, Job, JobStatus
from app.domain.tool import HttpAdapterError, HttpResponse, HttpStream, ToolContext
from app.infrastructure.queue import InProcessQueue
from app.registry import Registry
from app.repositories.memory import InMemoryStore, InMemoryUnitOfWork
from app.services.jobs import (
    JobService,
    ServiceUnavailable,
    WorkerTasks,
    recover_unfinished,
)
from app.tools.asleep import AsleepTool
from app.tools.fetch import MAX_TEXT_BYTES, FetchParams, FetchTool
from tests.fakes import (
    EchoParams,
    EchoResult,
    EchoTool,
    FakeHttp,
    FakeResponse,
    InMemoryTasks,
    make_dispatcher,
    make_job,
)

S = JobStatus
USER = uuid4()
LEASE = timedelta(seconds=5)
# В прошлом: срок попыток, начатых в T0, давно истёк.
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class Queue:
    """Очередь без исполнения; broken — Redis недоступен."""

    def __init__(self) -> None:
        self.broken: bool = False
        self.enqueued: list[UUID] = []

    async def enqueue(self, job_id: UUID, attempt: int = 1, delay: float = 0.0) -> None:
        if self.broken:
            raise ConnectionError("очередь недоступна")
        self.enqueued.append(job_id)

    def abort(self, job_id: UUID) -> None:
        pass


class QuickTimeoutTool(EchoTool):
    """Предел попытки (0 с) меньше timeout_seconds (1 с), как у asleep: lease дольше таймаута."""

    type: ClassVar[str] = "quick_timeout"
    timeout_seconds: ClassVar[int] = 1

    @override
    def timeout_for(self, params: EchoParams) -> int:
        return 0

    @override
    async def run(self, params: EchoParams, ctx: ToolContext) -> EchoResult:
        self.calls += 1
        await asyncio.sleep(1)
        return EchoResult(text=params.text)


class ShortEchoTool(EchoTool):
    type: ClassVar[str] = "short_echo"
    timeout_seconds: ClassVar[int] = 1


class FlakyFinishTasks(InMemoryTasks):
    """Первая запись результата падает: БД недоступна в момент finish."""

    def __init__(self, *jobs: Job) -> None:
        super().__init__(*jobs)
        self.finish_failures: int = 1

    @override
    async def finish(self, job_id: str, result: object, attempt: int) -> None:
        if self.finish_failures:
            self.finish_failures -= 1
            raise ConnectionError("БД недоступна")
        await super().finish(job_id, result, attempt)


class RacingUnitOfWork(InMemoryUnitOfWork):
    """Перед commit выполняет чужую операцию — она успевает записаться первой."""

    def __init__(
        self, store: InMemoryStore, before_commit: list[Callable[[], Awaitable[object]]]
    ) -> None:
        super().__init__(store)
        self._before_commit: list[Callable[[], Awaitable[object]]] = before_commit

    @override
    async def commit(self) -> None:
        while self._before_commit:
            _ = await self._before_commit.pop()()
        await super().commit()


class BrokenHttp:
    """Адаптер с ошибкой в коде: исключение не HttpAdapterError."""

    async def get(self, url: str, *, max_bytes: int) -> HttpResponse:
        raise RuntimeError("секрет: postgres://user:pass@db/jobs")

    def stream(self, url: str, *, max_bytes: int) -> HttpStream:
        raise NotImplementedError


def run_fetch(
    urls: list[str], http: FakeHttp | BrokenHttp
) -> tuple[JobStatus, object, dict[str, object] | None]:
    job = make_job("fetch", {"urls": urls})
    dispatcher = Dispatcher(InMemoryTasks(job), Registry([FetchTool()]), http, 3)
    asyncio.run(dispatcher.dispatch(str(job.id), 1))
    return job.status, job.result, job.error


def fetch_items(result: object) -> list[Mapping[str, object]]:
    assert isinstance(result, list)
    items: list[Mapping[str, object]] = []
    for item in result:  # pyright: ignore[reportUnknownVariableType]
        assert isinstance(item, dict)
        items.append(item)  # pyright: ignore[reportUnknownArgumentType]
    return items


# ---------------------------------------------------------------- повторы


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Баг (находка 1): после таймаута повтор приходит сразу, а срок попытки (lease) — "
        "максимальный timeout_seconds Registry; Job отклоняет попытку 2, и задание до "
        "перезапуска сервиса остаётся в running без сообщения в очереди"
    ),
)
def test_timeout_shorter_than_lease_retries_and_finally_fails_with_timeout() -> None:
    async def scenario() -> None:
        job = make_job("quick_timeout")
        tool = QuickTimeoutTool()
        dispatcher = make_dispatcher(InMemoryTasks(job), tool, max_attempts=2)
        queue = InProcessQueue(dispatcher.dispatch, retry_delay=0)

        await queue.enqueue(job.id)
        await queue.join()

        assert tool.calls == 2
        assert job.status is S.FAILED
        assert job.error is not None and job.error["code"] == "timeout"

    asyncio.run(scenario())


def test_retry_after_queue_outage_can_be_repeated_and_job_is_enqueued() -> None:
    async def scenario() -> None:
        store = InMemoryStore()
        queue = Queue()
        service = JobService(
            lambda: InMemoryUnitOfWork(store), Registry([AsleepTool()]), queue
        )
        job, _ = await service.create(USER, "k", "p", "asleep", {"seconds": 5})
        worker = WorkerTasks(lambda: InMemoryUnitOfWork(store))
        started = await worker.start(str(job.id), 1, LEASE)
        assert started is not None
        await worker.fail(str(job.id), {"code": "x", "message": "m", "details": {}}, 1)
        queue.broken = True
        with pytest.raises(ServiceUnavailable):
            _ = await service.retry(USER, job.id)
        queue.broken = False

        retried = await service.retry(USER, job.id)  # «запрос можно повторить позже»

        assert retried.status is S.RUNNING
        assert queue.enqueued == [job.id, job.id]

    asyncio.run(scenario())


def test_retry_when_worker_already_started_attempt_is_rejected_and_not_enqueued() -> None:
    # Находка 2: повтор retry разрешён, только пока задание ждёт воркера.
    async def scenario() -> None:
        store = InMemoryStore()
        queue = Queue()
        service = JobService(
            lambda: InMemoryUnitOfWork(store), Registry([AsleepTool()]), queue
        )
        job, _ = await service.create(USER, "k", "p", "asleep", {"seconds": 5})
        worker = WorkerTasks(lambda: InMemoryUnitOfWork(store))
        _ = await worker.start(str(job.id), 1, LEASE)
        await worker.fail(str(job.id), {"code": "x", "message": "m", "details": {}}, 1)
        _ = await service.retry(USER, job.id)
        _ = await worker.start(str(job.id), 1, LEASE)

        with pytest.raises(InvalidTransition):
            _ = await service.retry(USER, job.id)

        assert queue.enqueued == [job.id, job.id]

    asyncio.run(scenario())


def test_dispatch_of_job_cancelled_before_start_does_not_run_tool() -> None:
    # Находка 3: сообщение очереди пришло после отмены в created.
    async def scenario() -> None:
        job = make_job()
        job.cancel(at=T0)
        tasks = InMemoryTasks(job)
        tool = EchoTool()

        await make_dispatcher(tasks, tool).dispatch(str(job.id), 1)

        assert (tool.calls, job.status, job.result) == (0, S.CANCELLED, None)
        assert tasks.rejected == ["run from cancelled"]

    asyncio.run(scenario())


# ---------------------------------------------------------------- гонки


def test_worker_result_racing_user_cancel_is_dropped_and_job_stays_cancelled() -> None:
    # Находка 4: пользователь отменил задание между чтением и записью результата воркером.
    async def scenario() -> None:
        store = InMemoryStore()
        service = JobService(
            lambda: InMemoryUnitOfWork(store), Registry([AsleepTool()]), Queue()
        )
        job, _ = await service.create(USER, "k", "p", "asleep", {"seconds": 5})
        started = await WorkerTasks(lambda: InMemoryUnitOfWork(store)).start(
            str(job.id), 1, LEASE
        )
        assert started is not None
        hooks: list[Callable[[], Awaitable[object]]] = [
            lambda: service.cancel(USER, job.id)
        ]
        racing = WorkerTasks(lambda: RacingUnitOfWork(store, hooks))

        await racing.finish(str(job.id), {"slept_seconds": 5}, started.attempt)

        saved = await service.get(USER, job.id)
        assert (saved.status, saved.result) == (S.CANCELLED, None)

    asyncio.run(scenario())


def test_next_attempt_exactly_at_lease_deadline_is_accepted() -> None:
    # Находка 5: граница срока попытки — now == deadline.
    job = make_job()
    job.start_attempt(1, LEASE, at=T0)

    attempt = job.start_attempt(2, LEASE, at=T0 + LEASE)

    assert (attempt, job.status, job.attempt_deadline) == (2, S.RUNNING, T0 + 2 * LEASE)


def test_next_attempt_just_before_lease_deadline_is_rejected() -> None:
    job = make_job()
    job.start_attempt(1, LEASE, at=T0)

    with pytest.raises(InvalidTransition):
        _ = job.start_attempt(2, LEASE, at=T0 + LEASE - timedelta(microseconds=1))

    assert (job.attempt, job.attempt_deadline) == (1, T0 + LEASE)


# ---------------------------------------------------------------- граничные значения


def test_recover_unfinished_caps_attempt_and_waits_for_live_lease() -> None:
    # Находка 6: восстановление после рестарта на границах попыток и срока.
    async def scenario() -> None:
        store = InMemoryStore()
        now = datetime.now(UTC)
        created = make_job()
        exhausted = make_job()
        exhausted.start_attempt(5, LEASE, at=T0)  # max_attempts уменьшили до 3
        alive = make_job()
        alive.start_attempt(1, timedelta(hours=1), at=now)
        retried = make_job()
        retried.start_attempt(1, LEASE, at=T0)
        retried.fail({"code": "x"}, attempt=1, at=T0)
        retried.retry()
        finished = make_job()
        finished.start_attempt(1, LEASE, at=T0)
        finished.finish({}, attempt=1, at=T0)
        async with InMemoryUnitOfWork(store) as uow:
            for job in (created, exhausted, alive, retried, finished):
                await uow.jobs.add(job, "fp")
            await uow.commit()
        calls: dict[UUID, tuple[int, float]] = {}

        async def enqueue(job_id: UUID, attempt: int, delay: float) -> None:
            calls[job_id] = (attempt, delay)

        count = await recover_unfinished(lambda: InMemoryUnitOfWork(store), enqueue, 3)

        assert count == 4
        assert finished.id not in calls
        assert calls[created.id] == (1, 0.0)
        assert calls[exhausted.id] == (4, 0.0)  # max_attempts + 1 → worker_lost
        assert calls[retried.id] == (1, 0.0)
        attempt, delay = calls[alive.id]
        assert attempt == 2
        assert 3500 < delay <= 3600

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("status_code", "ok"), [(199, False), (200, True), (299, True), (300, False)]
)
def test_fetch_status_code_on_2xx_boundaries_sets_ok(
    status_code: int, ok: bool
) -> None:
    # Находка 7.
    url = "https://api.example.com/"
    http = FakeHttp({url: FakeResponse(url, status_code, "text/plain", b"x")})

    status, result, _ = run_fetch([url], http)

    item = fetch_items(result)[0]
    assert status is S.FINISHED
    assert (item["ok"], item["status_code"]) == (ok, status_code)


def test_fetch_invalid_json_with_json_content_type_returns_text() -> None:
    # Находка 8.
    url = "https://api.example.com/"
    http = FakeHttp({url: FakeResponse(url, 200, "application/json", b"{not json")})

    _, result, _ = run_fetch([url], http)

    assert fetch_items(result)[0]["body"] == "{not json"


def test_fetch_text_cut_inside_multibyte_char_is_truncated_without_error() -> None:
    # Находка 8: граница 64 КБ приходится на середину двухбайтового символа.
    url = "https://api.example.com/"
    content = b"a" + "я".encode() * MAX_TEXT_BYTES
    http = FakeHttp({url: FakeResponse(url, 200, "text/plain", content)})

    _, result, _ = run_fetch([url], http)

    body = fetch_items(result)[0]["body"]
    assert isinstance(body, str)
    assert len(body.encode()) <= MAX_TEXT_BYTES + 2
    assert body.endswith("�")


@pytest.mark.parametrize(
    "urls",
    [
        ["https://example.com", "https://example.com/"],
        ["https://EXAMPLE.com/", "https://example.com/"],
    ],
)
def test_fetch_urls_equal_after_normalization_are_rejected_as_not_unique(
    urls: list[str],
) -> None:
    # Находка 9.
    with pytest.raises(ValidationError) as exc_info:
        _ = FetchParams.model_validate({"urls": urls})

    assert [e["type"] for e in exc_info.value.errors()] == ["not_unique"]


# ---------------------------------------------------------------- отказ внешнего сервиса


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Баг (находка 10): БД недоступна при записи результата — очередь повторяет сразу, "
        "Job отклоняет попытку 2 до конца lease, и задание до перезапуска сервиса остаётся в running"
    ),
)
def test_result_write_failure_is_retried_and_job_finally_finishes() -> None:
    async def scenario() -> None:
        job = make_job("short_echo")
        tasks = FlakyFinishTasks(job)
        dispatcher = make_dispatcher(tasks, ShortEchoTool(), max_attempts=3)
        queue = InProcessQueue(dispatcher.dispatch, retry_delay=0)

        await queue.enqueue(job.id)
        await queue.join()

        assert job.status is S.FINISHED

    asyncio.run(scenario())


def test_fetch_adapter_timeout_is_item_error_and_job_finishes() -> None:
    # Находка 11.
    url = "https://slow.example.com/"
    http = FakeHttp(
        {url: HttpAdapterError("timeout", "Превышено время ожидания ответа")}
    )

    status, result, _ = run_fetch([url], http)

    assert status is S.FINISHED
    assert fetch_items(result)[0]["error"] == {
        "code": "timeout",
        "message": "Превышено время ожидания ответа",
    }


def test_fetch_unexpected_adapter_exception_fails_job_without_leaking_details() -> None:
    # Находка 12: исключение не HttpAdapterError выходит из TaskGroup как ExceptionGroup.
    status, _, error = run_fetch(
        ["https://a.example/", "https://b.example/"], BrokenHttp()
    )

    assert status is S.FAILED
    assert error is not None and error["code"] == "internal_error"
    assert "postgres" not in str(error)
