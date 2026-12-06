import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from app.dispatcher import JobToRun
from app.domain.job import InvalidTransition, Job, JobStatus
from app.domain.repository import (
    ConcurrentUpdate,
    DuplicateIdempotencyKey,
    JobPage,
    UnitOfWork,
)
from app.registry import Registry, UnknownToolError
from app.services.validation import FieldIssue, ValidationFailed, issues_from_pydantic

logger = logging.getLogger(__name__)

type UnitOfWorkFactory = Callable[[], UnitOfWork]

# Сколько раз повторить операцию, если задание изменили между чтением и записью.
_CONFLICT_RETRIES = 5


class JobQueue(Protocol):
    """Очередь заданий для воркера (ADR-0002). Сейчас — в процессе, позже — ARQ + Redis."""

    async def enqueue(self, job_id: UUID, attempt: int = 1, delay: float = 0.0) -> None:
        """Поставить попытку attempt (номер очереди, с 1) через delay секунд."""
        ...

    def abort(self, job_id: UUID) -> None:
        """Прервать выполняющийся Tool задания, если он есть."""
        ...


class JobNotFound(Exception):
    """Задания нет, оно удалено или чужое — эти случаи не различаются; в API — 404."""

    code: str = "not_found"

    def __init__(self, job_id: UUID) -> None:
        super().__init__("Задание не найдено")
        self.job_id: UUID = job_id


class IdempotencyKeyUsed(Exception):
    """Ключ принадлежит удалённому заданию (ADR-0001, ADR-0003); в API — 409."""

    code: str = "idempotency_key_used"

    def __init__(self, key: str) -> None:
        super().__init__(
            "Ключ уже использован удалённым заданием, передайте новый ключ"
        )
        self.key: str = key


class IdempotencyKeyMismatch(Exception):
    """Тот же ключ пришёл с другим телом запроса (ADR-0001); в API — 422."""

    code: str = "idempotency_key_mismatch"

    def __init__(self, key: str) -> None:
        super().__init__(
            "Ключ уже использован для задания с другим телом запроса, передайте новый ключ"
        )
        self.key: str = key


class ServiceUnavailable(Exception):
    """Не удалось поставить задание в очередь; в API — 503."""

    code: str = "service_unavailable"


def request_fingerprint(name: str, type_: str, params: Mapping[str, object]) -> str:
    """Отпечаток тела создания: тот же ключ с другим отпечатком — другое намерение."""
    canonical = json.dumps(
        {"name": name, "type": type_, "params": params},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


class JobService:
    """Операции пользователя над заданиями. Переходы проверяет сам Job, сервис только сохраняет итог."""

    def __init__(
        self, uow: UnitOfWorkFactory, registry: Registry, queue: JobQueue
    ) -> None:
        self._uow: UnitOfWorkFactory = uow
        self._registry: Registry = registry
        self._queue: JobQueue = queue

    async def create(
        self,
        user_id: UUID,
        idempotency_key: str,
        name: str,
        type_: str,
        params: Mapping[str, object],
    ) -> tuple[Job, bool]:
        """Создать задание или вернуть уже созданное с этим ключом; второй элемент — создано ли сейчас."""
        checked = self._check_params(type_, params)
        fingerprint = request_fingerprint(name, type_, checked)

        for _ in range(_CONFLICT_RETRIES):
            async with self._uow() as uow:
                stored = await uow.jobs.get_by_idempotency_key(user_id, idempotency_key)
                if stored is not None:
                    if stored.job.deleted_at is not None:
                        raise IdempotencyKeyUsed(idempotency_key)
                    if stored.fingerprint != fingerprint:
                        raise IdempotencyKeyMismatch(idempotency_key)
                    return stored.job, False

                job = Job(
                    user_id=user_id,
                    name=name,
                    type=type_,
                    params=checked,
                    idempotency_key=idempotency_key,
                )
                try:
                    await uow.jobs.add(job, fingerprint)
                except DuplicateIdempotencyKey:
                    continue  # параллельный запрос с тем же ключом успел раньше
                await uow.commit()
            break
        else:
            raise ConcurrentUpdate(idempotency_key)

        try:
            await self._queue.enqueue(job.id)
        except Exception as exc:
            # Задание без сообщения в очереди никто не выполнит: стираем, клиент повторит
            # запрос с тем же ключом (ADR-0002).
            logger.exception("job %s: не удалось поставить в очередь", job.id)
            async with self._uow() as uow:
                await uow.jobs.remove(job.id)
                await uow.commit()
            raise ServiceUnavailable from exc
        return job, True

    async def get(self, user_id: UUID, job_id: UUID) -> Job:
        async with self._uow() as uow:
            return _visible(await uow.jobs.get(job_id), user_id, job_id)

    async def list(
        self,
        user_id: UUID,
        *,
        status: JobStatus | None = None,
        schedule_id: UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> JobPage:
        async with self._uow() as uow:
            return await uow.jobs.list(
                user_id,
                status=status,
                schedule_id=schedule_id,
                limit=limit,
                offset=offset,
            )

    async def cancel(self, user_id: UUID, job_id: UUID) -> Job:
        job = await self._change(user_id, job_id, lambda j: j.cancel())
        # Статус cancelled уже записан — теперь прерываем Tool (ADR-0002).
        self._queue.abort(job_id)
        return job

    async def retry(self, user_id: UUID, job_id: UUID) -> Job:
        job = await self._change(user_id, job_id, _retry)
        try:
            await self._queue.enqueue(job_id)
        except Exception as exc:
            logger.exception(
                "job %s: не удалось поставить в очередь после retry", job_id
            )
            raise ServiceUnavailable from exc
        return job

    async def delete(self, user_id: UUID, job_id: UUID) -> None:
        _ = await self._change(user_id, job_id, lambda j: j.delete())

    async def _change(
        self, user_id: UUID, job_id: UUID, action: Callable[[Job], None]
    ) -> Job:
        for _ in range(_CONFLICT_RETRIES):
            async with self._uow() as uow:
                job = _visible(await uow.jobs.get(job_id), user_id, job_id)
                action(job)  # InvalidTransition / JobActive — состояние не меняется
                try:
                    await uow.jobs.save(job)
                    await uow.commit()
                except ConcurrentUpdate:
                    continue
                return job
        raise ConcurrentUpdate(job_id)

    def _check_params(
        self, type_: str, params: Mapping[str, object]
    ) -> dict[str, object]:
        try:
            tool = self._registry.get(type_)
        except UnknownToolError:
            raise ValidationFailed(
                [
                    FieldIssue(
                        field="type",
                        location="body",
                        code="unknown_type",
                        message=f"Неизвестный тип операции: {type_}",
                    )
                ]
            ) from None
        try:
            model = tool.params_model.model_validate(params)
        except ValidationError as exc:
            raise ValidationFailed(
                issues_from_pydantic(exc.errors(), "body", prefix=("params",))
            ) from None
        dumped: dict[str, object] = model.model_dump(mode="json")
        return dumped


def _retry(job: Job) -> None:
    # Повтор retry, пока задание ждёт воркера (например, после 503 очереди), — не переход:
    # статус не меняется, задание просто снова ставится в очередь (job-lifecycle.md).
    if not job.awaits_worker_after_retry:
        job.retry()


def _visible(job: Job | None, user_id: UUID, job_id: UUID) -> Job:
    if job is None or job.user_id != user_id or job.deleted_at is not None:
        raise JobNotFound(job_id)
    return job


class WorkerTasks:
    """TaskService для Dispatcher: каждая смена статуса — отдельная транзакция.

    Недопустимый переход не бросает исключение, а отбрасывается: например, результат Tool
    после отмены (job-lifecycle.md).
    """

    def __init__(self, uow: UnitOfWorkFactory) -> None:
        self._uow: UnitOfWorkFactory = uow

    async def start(
        self, job_id: str, attempt: int, lease: timedelta
    ) -> JobToRun | None:
        result: JobToRun | None = None

        def begin(job: Job) -> None:
            nonlocal result
            current = job.start_attempt(attempt, lease)
            result = JobToRun(
                id=str(job.id), type=job.type, params=job.params, attempt=current
            )

        return result if await self._apply(job_id, begin) else None

    async def finish(self, job_id: str, result: object, attempt: int) -> None:
        _ = await self._apply(job_id, lambda j: j.finish(result, attempt=attempt))

    async def fail(
        self, job_id: str, error: Mapping[str, object], attempt: int | None
    ) -> None:
        _ = await self._apply(job_id, lambda j: j.fail(error, attempt=attempt))

    async def release(self, job_id: str, attempt: int) -> None:
        _ = await self._apply(job_id, lambda j: j.release_attempt(attempt))

    async def _apply(self, job_id: str, action: Callable[[Job], None]) -> bool:
        for _ in range(_CONFLICT_RETRIES):
            async with self._uow() as uow:
                job = await uow.jobs.get(UUID(job_id))
                if job is None or job.deleted_at is not None:
                    return False
                try:
                    action(job)
                except InvalidTransition as exc:
                    logger.info("job %s: переход отклонён — %s", job_id, exc)
                    return False
                try:
                    # Статус и результат (или ошибка) — одна строка в одной транзакции.
                    await uow.jobs.save(job)
                    await uow.commit()
                except ConcurrentUpdate:
                    continue
                return True
        raise ConcurrentUpdate(job_id)


async def recover_unfinished(
    uow: UnitOfWorkFactory,
    enqueue: Callable[[UUID, int, float], Awaitable[None]],
    max_attempts: int,
) -> int:
    """После перезапуска снова ставит в очередь задания created и running: очередь в процессе не переживает рестарт.

    Прерванная попытка running продолжается следующим номером, когда истечёт её срок, —
    так же, как ARQ повторяет задание упавшего воркера (ADR-0002).
    """
    async with uow() as u:
        unfinished = await u.jobs.list_unfinished()
    now = _now()
    for job in unfinished:
        attempt, delay = 1, 0.0
        if job.status is JobStatus.RUNNING and job.attempt > job.attempt_base:
            attempt = min(job.attempt - job.attempt_base + 1, max_attempts + 1)
            if job.attempt_deadline is not None:
                delay = max(0.0, (job.attempt_deadline - now).total_seconds())
        await enqueue(job.id, attempt, delay)
    return len(unfinished)
