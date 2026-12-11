from collections.abc import Iterator

import pytest

from tests.external.fake_service import FakeService, run_fake_service


@pytest.fixture
def fake_service() -> Iterator[FakeService]:
    """Локальный fake внешнего сервиса на время одного теста."""
    with run_fake_service() as service:
        yield service


@pytest.fixture
def fake_service_url(fake_service: FakeService) -> str:
    return fake_service.base_url
