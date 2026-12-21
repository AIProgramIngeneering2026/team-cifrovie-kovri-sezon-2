import os
from dataclasses import dataclass, field
from uuid import UUID

# Локальный PostgreSQL из compose.yaml; пароль — не секрет, база только для разработки.
DEFAULT_DATABASE_URL = "postgresql+asyncpg://jobs:jobs@localhost:5432/jobs"
# Аутентификации пока нет: все задания принадлежат этому пользователю.
DEFAULT_USER_ID = UUID("00000000-0000-0000-0000-000000000001")


def _database_url() -> str:
    return os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)


def _max_attempts() -> int:
    return int(os.environ.get("JOB_MAX_ATTEMPTS", "3"))


def _proposal_agent_timeout() -> float:
    return float(os.environ.get("PROPOSAL_AGENT_TIMEOUT", "5"))


@dataclass(frozen=True)
class Settings:
    """Настройки из переменных окружения: DATABASE_URL, JOB_MAX_ATTEMPTS, PROPOSAL_AGENT_TIMEOUT."""

    database_url: str = field(default_factory=_database_url)
    max_attempts: int = field(default_factory=_max_attempts)
    # Сколько секунд ждать ответа агента, прежде чем вернуть 504 proposal_timeout.
    proposal_agent_timeout: float = field(default_factory=_proposal_agent_timeout)
    default_user_id: UUID = DEFAULT_USER_ID
