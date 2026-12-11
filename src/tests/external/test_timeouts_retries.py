# Практика 6, пункты 6.4 и 6.5: ограничение ожидания и повторы HttpxAdapter на локальном fake.
# Таймауты в тестах уменьшены до долей секунды; соотношения те же, что у рабочих значений.
import asyncio
import time

import pytest

from app.dispatcher import Dispatcher
from app.domain.job import JobStatus
from app.infrastructure.http import HttpxAdapter
from app.registry import Registry
from app.tools.fetch import FetchTool
from tests.external.fake_service import OK_BODY, FakeService, Route, drop
from tests.fakes import InMemoryTasks, make_job

pytestmark = pytest.mark.integration

OK = Route(200, "application/json", OK_BODY)
UNAVAILABLE = Route(503, "application/json", b'{"error": "unavailable"}')
NOT_FOUND = Route(404, "application/json", b'{"error": "not found"}')


def fast_adapter(**overrides: float) -> HttpxAdapter:
    options: dict[str, float] = {
        "retries": 2,
        "backoff": 0,
        "read_timeout": 0.2,
        "attempt_timeout": 0.5,
        "total_budget": 2.0,
    } | overrides
    return HttpxAdapter(
        retries=int(options["retries"]),
        backoff=options["backoff"],
        read_timeout=options["read_timeout"],
        attempt_timeout=options["attempt_timeout"],
        total_budget=options["total_budget"],
    )


def run_fetch(
    url: str, adapter: HttpxAdapter
) -> tuple[JobStatus, dict[str, object], float]:
    """Выполнить задание fetch через Dispatcher; вернуть статус, элемент результата и время."""
    job = make_job("fetch", {"urls": [url]})

    async def scenario() -> None:
        try:
            dispatcher = Dispatcher(
                InMemoryTasks(job), Registry([FetchTool()]), adapter, max_attempts=3
            )
            await dispatcher.dispatch(str(job.id), 1)
        finally:
            await adapter.aclose()

    started = time.monotonic()
    asyncio.run(scenario())
    elapsed = time.monotonic() - started
    assert isinstance(job.result, list)
    item = job.result[0]  # pyright: ignore[reportUnknownVariableType]
    assert isinstance(item, dict)
    return job.status, item, elapsed  # pyright: ignore[reportUnknownVariableType]


def error_code(item: dict[str, object]) -> object:
    error = item["error"]
    assert isinstance(error, dict)
    return error["code"]  # pyright: ignore[reportUnknownVariableType]


# --- 6.4 Ограничение ожидания ------------------------------------------------------


def test_6_4_hanging_service_gives_timeout_item_and_job_finishes_within_budget(
    fake_service: FakeService,
) -> None:
    url = fake_service.route("/hang", Route(200, "application/json", OK_BODY, delay=30))

    status, item, elapsed = run_fetch(url, fast_adapter())

    assert status is JobStatus.FINISHED
    assert item["ok"] is False
    assert error_code(item) == "timeout"
    assert elapsed < 2.0 + 0.5  # общий бюджет, а не 30 с зависшего сервиса
    assert (
        fake_service.request_count("/hang") == 3
    )  # таймаут — временный сбой: 1 + 2 повтора


def test_6_4_slow_body_is_cut_by_attempt_timeout_although_each_chunk_is_in_time(
    fake_service: FakeService,
) -> None:
    # Каждый байт приходит быстрее read_timeout (0.1 < 0.2), но тело целиком — за ~3 с:
    # прерывает только предел всей попытки.
    url = fake_service.route(
        "/slow", Route(200, "application/json", OK_BODY, chunk_delay=0.1)
    )

    status, item, elapsed = run_fetch(url, fast_adapter(retries=0))

    assert status is JobStatus.FINISHED
    assert item["ok"] is False
    assert error_code(item) == "timeout"
    assert elapsed < 0.5 + 0.5


# --- 6.5 Ограниченные повторы ------------------------------------------------------


def test_6_5_temporary_failure_is_retried_and_succeeds(
    fake_service: FakeService,
) -> None:
    url = fake_service.route("/flaky", UNAVAILABLE, OK)

    status, item, _ = run_fetch(url, fast_adapter())

    assert status is JobStatus.FINISHED
    assert item["ok"] is True
    assert item["body"] == {"value": 1, "report": "ok"}
    assert fake_service.request_count("/flaky") == 2


def test_6_5_dropped_connection_is_retried_and_succeeds(
    fake_service: FakeService,
) -> None:
    url = fake_service.route("/drop-once", drop(), OK)

    status, item, _ = run_fetch(url, fast_adapter())

    assert status is JobStatus.FINISHED
    assert item["ok"] is True
    assert fake_service.request_count("/drop-once") == 2


def test_6_5_permanent_failure_is_not_retried(fake_service: FakeService) -> None:
    url = fake_service.route("/missing", NOT_FOUND, OK)

    status, item, _ = run_fetch(url, fast_adapter())

    assert status is JobStatus.FINISHED
    assert item["ok"] is False
    assert item["status_code"] == 404
    assert error_code(item) == "http_status"
    assert fake_service.request_count("/missing") == 1  # 404 повтором не лечится


def test_6_5_retries_stop_at_limit(fake_service: FakeService) -> None:
    url = fake_service.route("/down", UNAVAILABLE)

    status, item, _ = run_fetch(url, fast_adapter())

    assert status is JobStatus.FINISHED
    assert item["ok"] is False
    assert item["status_code"] == 503
    assert error_code(item) == "http_status"
    assert fake_service.request_count("/down") == 3  # 1 + retries=2


def test_6_5_retry_is_not_started_when_it_does_not_fit_into_budget(
    fake_service: FakeService,
) -> None:
    # Попытка — 0.4 с, бюджет — 1 с: после двух таймаутов осталось 0.2 с, третья не начинается,
    # хотя по числу повторов (5) она разрешена.
    url = fake_service.route("/hang", Route(200, "application/json", OK_BODY, delay=30))
    adapter = fast_adapter(
        retries=5, read_timeout=10, attempt_timeout=0.4, total_budget=1.0
    )

    status, item, elapsed = run_fetch(url, adapter)

    assert status is JobStatus.FINISHED
    assert error_code(item) == "timeout"
    assert fake_service.request_count("/hang") == 2
    assert elapsed < 1.0 + 0.3
