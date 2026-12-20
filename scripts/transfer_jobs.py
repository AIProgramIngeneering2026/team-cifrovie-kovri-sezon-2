import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app.infrastructure.transfer import transfer_jobs  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Перенести задания из прежней базы в новую (docs/operations.md, «Перенос данных»)."
    )
    _ = parser.add_argument(
        "--source",
        required=True,
        help="адрес прежней базы, например sqlite+aiosqlite:///./jobs.db",
    )
    _ = parser.add_argument(
        "--target", required=True, help="адрес новой базы со схемой из миграций"
    )
    args = parser.parse_args()
    report = asyncio.run(transfer_jobs(str(args.source), str(args.target)))  # pyright: ignore[reportAny]
    print(
        f"перенесено: {report.copied}, уже были: {report.skipped}, "
        + f"всего в новой базе: {report.total_in_target}"
    )


if __name__ == "__main__":
    main()
