from collections.abc import Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.domain.job import Job, JobStatus


class DuplicateIdempotencyKey(Exception):
    """Пара (user_id, idempotency_key) уже занята: задание с этим ключом сохранено раньше."""


class ConcurrentUpdate(Exception):
    """Задание изменили после того, как его прочитали: операцию нужно повторить с новым состоянием."""


@dataclass(frozen=True)
class StoredJob:
    """Задание вместе с отпечатком тела запроса, которым его создали (ADR-0001)."""

    job: Job
    fingerprint: str


@dataclass(frozen=True)
class JobPage:
    items: Sequence[Job]
    total: int


class JobRepository(Protocol):
    """Хранилище заданий. Изменения применяются только при commit единицы работы."""

    async def add(self, job: Job, fingerprint: str) -> None:
        """Сохранить новое задание; занятый ключ идемпотентности — DuplicateIdempotencyKey."""
        ...

    async def get(self, job_id: UUID) -> Job | None:
        """Задание по id, в том числе удалённое: видимость решает сервис."""
        ...

    async def get_by_idempotency_key(
        self, user_id: UUID, key: str
    ) -> StoredJob | None: ...

    async def list(
        self,
        user_id: UUID,
        *,
        status: JobStatus | None,
        schedule_id: UUID | None,
        limit: int,
        offset: int,
    ) -> JobPage:
        """Неудалённые задания пользователя, новые первыми."""
        ...

    async def save(self, job: Job) -> None:
        """Записать изменения прочитанного задания; если его успели изменить — ConcurrentUpdate."""
        ...

    async def remove(self, job_id: UUID) -> None:
        """Стереть запись: только когда задание не удалось поставить в очередь (ADR-0002)."""
        ...

    async def list_unfinished(self) -> Sequence[Job]:
        """Неудалённые задания в created и running — их снова ставят в очередь после перезапуска."""
        ...


class UnitOfWork(Protocol):
    """Одна транзакция: всё, что записано через jobs, применяется при commit целиком или не применяется."""

    @property
    def jobs(self) -> JobRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...
