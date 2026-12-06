from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.domain.job import (
    TRANSITIONS,
    InvalidTransition,
    Job,
    JobAction,
    JobActive,
    JobStatus,
    StaleAttempt,
)

S = JobStatus
A = JobAction
T0 = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
T1 = T0 + timedelta(seconds=10)
ERROR: dict[str, object] = {"code": "network_error", "message": "…", "details": {}}
LEASE = timedelta(seconds=5)

# Ожидаемая таблица из docs/job-lifecycle.md, «Разрешённые переходы».
ALLOWED = {
    (S.CREATED, A.RUN): S.RUNNING,
    (S.RUNNING, A.FINISH): S.FINISHED,
    (S.RUNNING, A.FAIL): S.FAILED,
    (S.CREATED, A.CANCEL): S.CANCELLED,
    (S.RUNNING, A.CANCEL): S.CANCELLED,
    (S.FAILED, A.RETRY): S.RUNNING,
}
# Полная таблица «статус × действие» (docs/testing.md, критический сценарий 1).
ALL_PAIRS = [(s, a) for s in S for a in A]
ALLOWED_PAIRS = [p for p in ALL_PAIRS if p in ALLOWED]
FORBIDDEN_PAIRS = [p for p in ALL_PAIRS if p not in ALLOWED]


def pair_id(pair: tuple[JobStatus, JobAction]) -> str:
    status, action = pair
    return f"{status}-{action}"


def make_job(status: JobStatus = S.CREATED) -> Job:
    return Job(
        user_id=uuid4(),
        name="pause",
        type="asleep",
        params={"seconds": 10},
        idempotency_key=str(uuid4()),
        status=status,
        created_at=T0,
        # Задание, которое воркер уже брал, имеет текущую попытку 1.
        attempt=0 if status is S.CREATED else 1,
    )


def apply(job: Job, action: JobAction) -> None:
    match action:
        case A.RUN:
            job.run(T1)
        case A.FINISH:
            job.finish({"slept_seconds": 10}, attempt=job.attempt, at=T1)
        case A.FAIL:
            job.fail(ERROR, attempt=job.attempt, at=T1)
        case A.CANCEL:
            job.cancel(T1)
        case A.RETRY:
            job.retry()


def snapshot(job: Job) -> tuple[object, ...]:
    return (
        job.status,
        job.result,
        job.error,
        job.started_at,
        job.finished_at,
        job.attempt,
        job.attempt_base,
        job.attempt_deadline,
    )


def test_transition_table_in_code_matches_lifecycle_doc() -> None:
    table = {
        (src, action): target
        for action, (sources, target) in TRANSITIONS.items()
        for src in sources
    }

    assert table == ALLOWED


def test_transition_table_any_action_never_returns_to_created() -> None:
    targets = [target for _, target in TRANSITIONS.values()]

    assert S.CREATED not in targets


@pytest.mark.parametrize(
    ("status", "action"), ALLOWED_PAIRS, ids=map(pair_id, ALLOWED_PAIRS)
)
def test_job_transition_allowed_pair_changes_status(
    status: JobStatus, action: JobAction
) -> None:
    job = make_job(status)

    apply(job, action)

    assert job.status == ALLOWED[(status, action)]


@pytest.mark.parametrize(
    ("status", "action"), FORBIDDEN_PAIRS, ids=map(pair_id, FORBIDDEN_PAIRS)
)
def test_job_transition_forbidden_pair_raises_and_keeps_state(
    status: JobStatus, action: JobAction
) -> None:
    job = make_job(status)
    before = snapshot(job)

    with pytest.raises(InvalidTransition) as exc_info:
        apply(job, action)

    assert snapshot(job) == before
    assert exc_info.value.code == "invalid_transition"
    assert exc_info.value.details == {
        "task_id": str(job.id),
        "status": status,
        "action": action,
    }


@pytest.mark.parametrize(("status", "action"), ALL_PAIRS, ids=map(pair_id, ALL_PAIRS))
def test_job_can_any_pair_matches_transition_table(
    status: JobStatus, action: JobAction
) -> None:
    job = make_job(status)

    allowed = job.can(action)

    assert allowed is ((status, action) in ALLOWED)


@pytest.mark.parametrize(
    ("status", "terminal"),
    [
        (S.CREATED, False),
        (S.RUNNING, False),
        (S.FAILED, False),
        (S.FINISHED, True),
        (S.CANCELLED, True),
    ],
)
def test_job_is_terminal_by_status_matches_lifecycle_doc(
    status: JobStatus, terminal: bool
) -> None:
    job = make_job(status)

    is_terminal = job.is_terminal

    assert is_terminal is terminal


def test_job_happy_path_run_then_finish_saves_result_and_timestamps() -> None:
    job = make_job()

    job.run(T0)
    job.finish({"slept_seconds": 10}, attempt=1, at=T1)

    assert (job.status, job.started_at, job.finished_at) == (S.FINISHED, T0, T1)
    assert job.result == {"slept_seconds": 10}
    assert job.error is None
    assert job.is_terminal


def test_job_fail_from_running_saves_error_copy_and_time() -> None:
    job = make_job()
    job.run(T0)
    error = dict(ERROR)

    job.fail(error, attempt=1, at=T1)
    error["code"] = "changed"

    assert (job.status, job.finished_at, job.result) == (S.FAILED, T1, None)
    assert job.error == ERROR


def test_job_cancel_from_created_sets_finished_at() -> None:
    job = make_job()

    job.cancel(T1)

    assert (job.status, job.finished_at, job.started_at) == (S.CANCELLED, T1, None)


def test_job_start_attempt_from_created_runs_and_sets_deadline() -> None:
    job = make_job()

    attempt = job.start_attempt(1, LEASE, at=T0)

    assert attempt == 1
    assert (job.status, job.started_at, job.attempt_deadline) == (
        S.RUNNING,
        T0,
        T0 + LEASE,
    )


def test_job_retry_after_fail_clears_previous_error() -> None:
    job = make_job()
    job.run(T0)
    job.fail(ERROR, attempt=1, at=T0)

    job.retry()

    assert (job.status, job.error, job.finished_at) == (S.RUNNING, None, None)


def test_job_retry_then_first_queue_attempt_continues_numbering() -> None:
    # После retry задание ждёт воркера: времени старта ещё нет, а нумерация попыток
    # сквозная — первая попытка очереди после retry получает следующий номер.
    job = make_job()
    job.run(T0)
    job.fail(ERROR, attempt=1, at=T0)
    job.retry()
    started_after_retry = job.started_at

    attempt = job.start_attempt(1, LEASE, at=T1)

    assert started_after_retry is None
    assert attempt == 2
    assert (job.started_at, job.attempt) == (T1, 2)


@pytest.mark.parametrize("action", [A.FINISH, A.FAIL])
def test_z4_job_result_of_attempt_before_retry_is_rejected(action: JobAction) -> None:
    # Попытка 1 упала по таймауту → failed → retry; Tool первой попытки всё же вернул итог.
    job = make_job()
    job.run(T0)
    job.fail(ERROR, attempt=1, at=T0)
    job.retry()

    with pytest.raises(StaleAttempt) as exc_info:
        if action is A.FINISH:
            job.finish({"slept_seconds": 10}, attempt=1, at=T1)
        else:
            job.fail(ERROR, attempt=1, at=T1)

    assert (job.status, job.result, job.finished_at) == (S.RUNNING, None, None)
    assert exc_info.value.code == "invalid_transition"
    assert exc_info.value.details["attempt"] == "1"
    assert exc_info.value.details["current_attempt"] == "1"


def test_z4_job_fail_without_attempt_after_retry_before_start_is_rejected() -> None:
    # После retry текущей попытки ещё нет: worker_lost «за неё» закрыть задание не может.
    job = make_job()
    job.run(T0)
    job.fail(ERROR, attempt=1, at=T0)
    job.retry()

    with pytest.raises(StaleAttempt):
        job.fail(ERROR, attempt=None, at=T1)

    assert (job.status, job.error) == (S.RUNNING, None)


def test_z4_job_result_of_current_attempt_after_retry_is_accepted() -> None:
    job = make_job()
    job.run(T0)
    job.fail(ERROR, attempt=1, at=T0)
    job.retry()
    attempt = job.start_attempt(1, LEASE, at=T0)  # очередь снова начинает с 1
    with pytest.raises(StaleAttempt):
        # Старый Tool тоже был «попыткой 1» очереди, но до retry — его итог не принимается.
        job.finish({"slept_seconds": 10}, attempt=1, at=T1)

    job.finish({"slept_seconds": 10}, attempt=attempt, at=T1)

    assert (job.status, job.result) == (S.FINISHED, {"slept_seconds": 10})


def test_job_fail_without_attempt_number_after_crash_fails_job() -> None:
    # Воркер упал: попытка сама не ответила, Dispatcher фиксирует worker_lost за неё.
    job = make_job()
    _ = job.start_attempt(1, LEASE, at=T0)

    job.fail(ERROR, attempt=None, at=T1)

    assert (job.status, job.attempt_deadline) == (S.FAILED, None)


def test_job_finish_after_cancel_is_rejected_and_result_dropped() -> None:
    # Пользователь отменил задание, пока Tool завершался: результат отбрасывается.
    job = make_job()
    job.run(T0)
    job.cancel(T0)

    with pytest.raises(InvalidTransition):
        job.finish({"slept_seconds": 10}, attempt=1, at=T1)

    assert (job.status, job.result, job.finished_at) == (S.CANCELLED, None, T0)


@pytest.mark.parametrize("status", [S.FINISHED, S.FAILED, S.CANCELLED])
def test_job_delete_inactive_job_keeps_status(status: JobStatus) -> None:
    job = make_job(status)

    job.delete(T1)

    assert (job.status, job.deleted_at) == (status, T1)


@pytest.mark.parametrize("status", [S.CREATED, S.RUNNING])
def test_job_delete_active_job_is_rejected_and_not_deleted(status: JobStatus) -> None:
    job = make_job(status)

    with pytest.raises(JobActive) as exc_info:
        job.delete(T1)

    assert exc_info.value.code == "task_active"
    assert (job.status, job.deleted_at) == (status, None)


def test_awaits_worker_after_retry_when_no_attempt_started_is_true() -> None:
    job = make_job(S.FAILED)

    job.retry()

    assert job.awaits_worker_after_retry is True


@pytest.mark.parametrize(
    "status", [S.CREATED, S.RUNNING, S.FINISHED, S.FAILED, S.CANCELLED]
)
def test_awaits_worker_after_retry_when_not_after_retry_is_false(
    status: JobStatus,
) -> None:
    job = make_job(status)

    awaits = job.awaits_worker_after_retry

    assert awaits is False


def test_release_attempt_when_current_attempt_ended_allows_next_attempt_now() -> None:
    job = make_job()
    _ = job.start_attempt(1, timedelta(hours=1), at=T0)
    released_at = T0 + timedelta(seconds=2)

    job.release_attempt(1, at=released_at)
    attempt = job.start_attempt(2, LEASE, at=released_at)

    assert attempt == 2
    assert job.status is S.RUNNING
    assert job.attempt_deadline == released_at + LEASE


def test_release_attempt_when_attempt_is_stale_keeps_deadline() -> None:
    job = make_job()
    _ = job.start_attempt(1, LEASE, at=T0)
    _ = job.start_attempt(2, LEASE, at=T0 + LEASE)
    deadline = job.attempt_deadline

    job.release_attempt(1, at=T0 + LEASE)

    assert job.attempt_deadline == deadline
    with pytest.raises(InvalidTransition):
        _ = job.start_attempt(3, LEASE, at=T0 + LEASE)


@pytest.mark.parametrize("status", [S.CREATED, S.FINISHED, S.FAILED, S.CANCELLED])
def test_release_attempt_when_job_not_running_changes_nothing(
    status: JobStatus,
) -> None:
    job = make_job(status)
    before = (job.status, job.attempt, job.attempt_deadline)

    job.release_attempt(job.attempt, at=T0)

    assert (job.status, job.attempt, job.attempt_deadline) == before
