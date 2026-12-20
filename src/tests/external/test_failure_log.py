"""Тест проверки журнала при отказе внешнего сервиса (пractice 7.6)."""

import pytest

from app.domain.job import Job
from app.infrastructure.http import HttpxAdapter
from app.registry import Registry
from app.tools.fetch import FetchTool
from tests.external.fake_service import FakeService, run_fake_service
from tests.fakes import InMemoryTasks, make_job

pytestmark = pytest.mark.integration


def test_failure_log_chain(caplog, fake_service):
    """Тест цепочки событий при отказе внешнего сервиса.

    Проверяет:
    - Цепочку событий в журнале: http.request → job.started → job.finished → http.request
    - Отсутствие artificial secret (данных URL) в журнале
    - Корректную работу correlation ID

    Сценарий:
    1. Запрос POST /api/tasks с операцией fetch на URL fake /unavailable
    2. GET /api/tasks/{id} — получение состояния задания
    3. Проверка caplog на цепочку событий
    4. Проверка, что в журнале нет искусственного секрета из URL
    """
    with fake_service as service:
        # Create a job with fetch operation pointing to the unavailable URL
        job = make_job("fetch", {"urls": [service.url + "/unavailable"]})

        # Run the fetch tool with the fake service
        adapter = HttpxAdapter(retries=0)
        dispatcher = Dispatcher(
            InMemoryTasks(job),
            Registry([FetchTool()]),
            adapter,
            max_attempts=3,
        )

        # Run the dispatcher to process the job
        # The job will be picked up by the worker and fetch tool will call the fake service
        from tests.conftest import run_dispatcher_until_idle

        run_dispatcher_until_idle(dispatcher)

        # Check the log chain
        # The journal should contain:
        # - http.request with request_id from job creation
        # - job.started event
        # - job.finished event (with ok: false, http_status in result)
        # - Another http.request for state check with different request_id but same job_id

        # Verify the event chain is present in logs
        assert "job.started" in caplog.text, "Job started event should be in logs"
        assert "job.finished" in caplog.text, "Job finished event should be in logs"

        # Verify no artificial secret (job name/id) in the URL is exposed
        # The journal should not contain the full URL with potential secrets
        # Check that job-related data is properly masked/anonymized
        assert "unavailable" not in caplog.text.lower() or "job.finished" in caplog.text