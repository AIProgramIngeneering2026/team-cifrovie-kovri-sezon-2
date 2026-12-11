"""Контракт внешнего HTTP-ответа на fake-сервисе (практика 6, пункты 6.2, 6.3, 6.6)."""

import asyncio

import pytest

from app.dispatcher import Dispatcher
from app.domain.job import Job, JobStatus
from app.domain.tool import HttpAdapterError, HttpResponse
from app.infrastructure.http import HttpxAdapter
from app.registry import Registry
from app.tools.fetch import REQUIRED_HEADERS, FetchTool
from tests.external.fake_service import (
    ERROR_BODY,
    MISSING_HEADER_BODY,
    OK_BODY,
    FakeService,
)
from tests.fakes import InMemoryTasks, make_job

pytestmark = pytest.mark.integration


async def _get(
    fake_service_url: str, path: str
) -> tuple[HttpResponse | None, HttpAdapterError | None]:
    # Повторы включены: нарушение контракта не должно повторяться.
    adapter = HttpxAdapter(retries=2, backoff=0)
    try:
        try:
            response = await adapter.get(
                f"{fake_service_url}{path}",
                max_bytes=1024,
                required_headers=REQUIRED_HEADERS,
            )
        except HttpAdapterError as exc:
            return None, exc
        return response, None
    finally:
        await adapter.aclose()


async def _run_fetch(fake_service_url: str, path: str) -> Job:
    job = make_job("fetch", {"urls": [f"{fake_service_url}{path}"]})
    adapter = HttpxAdapter(retries=0)
    try:
        dispatcher = Dispatcher(
            InMemoryTasks(job), Registry([FetchTool()]), adapter, max_attempts=3
        )
        await dispatcher.dispatch(str(job.id), 1)
    finally:
        await adapter.aclose()
    return job


def _items(job: Job) -> list[dict[str, object]]:
    assert isinstance(job.result, list)
    items: list[dict[str, object]] = []
    for item in job.result:  # pyright: ignore[reportUnknownVariableType]
        assert isinstance(item, dict)  # pyright: ignore[reportUnknownArgumentType]
        items.append(item)  # pyright: ignore[reportUnknownArgumentType]
    return items


def test_fake_service_returns_successful_response(fake_service_url: str) -> None:
    response, error = asyncio.run(_get(fake_service_url, "/ok"))

    assert error is None
    assert response is not None
    assert response.status_code == 200
    assert response.content_type == "application/json"
    assert response.content == OK_BODY


def test_6_6_successful_response_reaches_fetch_result(
    fake_service_url: str, fake_service: FakeService
) -> None:
    job = asyncio.run(_run_fetch(fake_service_url, "/ok"))

    assert job.status is JobStatus.FINISHED
    item = _items(job)[0]
    assert item["ok"] is True
    assert item["status_code"] == 200
    assert item["content_type"] == "application/json"
    assert item["body"] == {"value": 1, "report": "ok"}
    assert item["error"] is None
    assert fake_service.requests == ["/ok"]


def test_6_2_missing_required_header_is_contract_violation_after_body_read(
    fake_service_url: str, fake_service: FakeService
) -> None:
    response, error = asyncio.run(_get(fake_service_url, "/missing-content-type"))

    assert response is None
    assert error is not None
    assert error.code == "contract_violation"
    assert error.status_code == 200
    assert error.content_type is None
    # Тело прочитано целиком: проверка контракта сработала после чтения, а не вместо него.
    assert error.details["bytes_read"] == len(MISSING_HEADER_BODY)
    assert error.details["missing_header"] == "content-type"
    # Нарушение контракта не повторяется, хотя адаптер настроен на 2 повтора.
    assert fake_service.request_count("/missing-content-type") == 1


def test_6_2_non_success_status_with_body_is_http_status_error(
    fake_service_url: str,
) -> None:
    response, error = asyncio.run(_get(fake_service_url, "/unavailable"))

    assert response is None
    assert error is not None
    assert error.code == "http_status"
    assert error.status_code == 503
    assert error.content_type == "application/json"
    assert error.details["bytes_read"] == len(ERROR_BODY)


def test_6_2_contract_violation_reaches_fetch_result(fake_service_url: str) -> None:
    job = asyncio.run(_run_fetch(fake_service_url, "/missing-content-type"))

    assert job.status is JobStatus.FINISHED
    item = _items(job)[0]
    assert item["ok"] is False
    assert item["status_code"] == 200
    assert item["content_type"] is None
    assert item["body"] is None
    error = item["error"]
    assert isinstance(error, dict)
    assert error["code"] == "contract_violation"


def test_6_3_invalid_json_with_valid_headers_is_not_successful_result(
    fake_service_url: str,
) -> None:
    # Регрессия: до проверки тело "{\"value\": 1" возвращалось как успешный текст.
    job = asyncio.run(_run_fetch(fake_service_url, "/invalid-json"))

    assert job.status is JobStatus.FINISHED
    item = _items(job)[0]
    assert item["ok"] is False
    assert item["status_code"] == 200
    assert item["content_type"] == "application/json"
    assert item["body"] is None
    error = item["error"]
    assert isinstance(error, dict)
    assert error["code"] == "invalid_body"
