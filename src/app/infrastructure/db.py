from datetime import UTC, datetime
from typing import override
from uuid import UUID

from sqlalchemy import (
    JSON,
    DateTime,
    Dialect,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    Uuid,
    event,
)
from sqlalchemy.engine import Connection
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import ConnectionPoolEntry


class UtcDateTime(TypeDecorator[datetime]):
    """Время всегда в UTC: SQLite не хранит часовой пояс, поэтому пишем без него и восстанавливаем при чтении."""

    impl: DateTime = DateTime()  # pyright: ignore[reportIncompatibleVariableOverride]
    cache_ok: bool | None = True

    @override
    def process_bind_param(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        if value is None:
            return None
        return value.astimezone(UTC).replace(tzinfo=None)

    @override
    def process_result_value(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    """Модели таблиц. Схема создаётся и меняется только миграциями (migrations/)."""


class JobRecord(Base):
    """Строка задания: статус, результат и ошибка — в одной строке, поэтому меняются одной транзакцией."""

    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_jobs_user_idempotency_key"
        ),
        Index("ix_jobs_user_created", "user_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(64))
    params: Mapped[dict[str, object]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16))
    result: Mapped[object | None] = mapped_column(JSON, nullable=True)
    error: Mapped[dict[str, object] | None] = mapped_column(JSON, nullable=True)
    schedule_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(255))
    # sha256 тела создания: тот же ключ с другим телом — 422 (ADR-0001).
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    attempt: Mapped[int] = mapped_column(Integer)
    attempt_base: Mapped[int] = mapped_column(Integer)
    attempt_deadline: Mapped[datetime | None] = mapped_column(
        UtcDateTime, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # Версия строки: UPDATE проходит, только если строку не изменили после чтения (иначе StaleDataError).
    version: Mapped[int] = mapped_column(Integer)

    __mapper_args__ = {"version_id_col": version}  # pyright: ignore[reportUnannotatedClassAttribute]


class ProposalRecord(Base):
    """Проверенный ответ агента по одной завершённой попытке задания (proposal-contract.md, §5)."""

    __tablename__ = "job_proposals"
    __table_args__ = (
        # Одно предложение на попытку: параллельный анализ получает существующее.
        UniqueConstraint("job_id", "attempt", name="uq_job_proposals_job_attempt"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    job_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("jobs.id"))
    attempt: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    evidence: Mapped[list[dict[str, object]]] = mapped_column(JSON)
    confidence: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class DecisionRecord(Base):
    """Решение оператора — отдельно от ответа агента; первичный ключ даёт одно решение на предложение."""

    __tablename__ = "proposal_decisions"

    proposal_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("job_proposals.id"), primary_key=True
    )
    choice: Mapped[str] = mapped_column(String(16))
    comment: Mapped[str] = mapped_column(Text)
    decided_at: Mapped[datetime] = mapped_column(UtcDateTime)


metadata = Base.metadata


def create_engine(url: str) -> AsyncEngine:
    # Значения параметров SQL — данные пользователя: в текст ошибок и в журнал не попадают.
    engine = create_async_engine(url, hide_parameters=True)
    if engine.dialect.name == "sqlite":
        _configure_sqlite(engine)
    return engine


def _configure_sqlite(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(  # pyright: ignore[reportUnusedFunction]
        dbapi_connection: DBAPIConnection, _record: ConnectionPoolEntry
    ) -> None:
        # Транзакции открываем сами (ниже), драйвер не должен делать это за нас.
        dbapi_connection.isolation_level = None  # pyright: ignore[reportAttributeAccessIssue]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

    @event.listens_for(engine.sync_engine, "begin")
    def _on_begin(conn: Connection) -> None:  # pyright: ignore[reportUnusedFunction]
        # API и воркер пишут в одну базу: транзакция сразу берёт блокировку записи,
        # поэтому чтение и запись внутри неё видят одно состояние.
        _ = conn.exec_driver_sql("BEGIN IMMEDIATE")
