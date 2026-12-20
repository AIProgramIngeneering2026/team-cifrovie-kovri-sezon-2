from dataclasses import dataclass

from sqlalchemy import Table, func, select

from app.infrastructure.db import JobRecord, create_engine

_BATCH = 500


@dataclass(frozen=True)
class TransferReport:
    copied: int
    skipped: int  # уже были в новой базе — повторный перенос не создаёт дубликатов
    total_in_target: int


async def transfer_jobs(source_url: str, target_url: str) -> TransferReport:
    """Переносит строки jobs из прежней базы в новую, где схема уже создана миграциями.

    Строка переносится целиком: статус, результат, ошибка, ключ идемпотентности, номер попытки
    и версия, поэтому задание в новой базе продолжается с того же состояния (docs/operations.md).
    """
    jobs: Table = JobRecord.__table__  # pyright: ignore[reportAssignmentType]
    source = create_engine(source_url)
    target = create_engine(target_url)
    copied = skipped = 0
    try:
        async with source.connect() as src, target.begin() as dst:
            existing = set((await dst.execute(select(jobs.c.id))).scalars())
            result = await src.stream(select(jobs).order_by(jobs.c.created_at))
            async for partition in result.mappings().partitions(_BATCH):
                rows = [dict(row) for row in partition if row["id"] not in existing]
                skipped += len(partition) - len(rows)
                if rows:
                    _ = await dst.execute(jobs.insert(), rows)
                    copied += len(rows)
            total = (
                await dst.execute(select(func.count()).select_from(jobs))
            ).scalar_one()
    finally:
        await source.dispose()
        await target.dispose()
    return TransferReport(copied=copied, skipped=skipped, total_in_target=int(total))
