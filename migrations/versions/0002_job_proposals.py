"""Предложения агента и решения оператора (практика 8)

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Только новые таблицы: jobs и данные заданий не меняются, старый клиент читает их как раньше.
    _ = op.create_table(
        "job_proposals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id"), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("job_id", "attempt", name="uq_job_proposals_job_attempt"),
    )
    _ = op.create_table(
        "proposal_decisions",
        sa.Column(
            "proposal_id",
            sa.Uuid(),
            sa.ForeignKey("job_proposals.id"),
            primary_key=True,
        ),
        sa.Column("choice", sa.String(16), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("proposal_decisions")
    op.drop_table("job_proposals")
