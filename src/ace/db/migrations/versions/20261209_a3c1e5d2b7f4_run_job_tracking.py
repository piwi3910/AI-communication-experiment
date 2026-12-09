"""track runs as jobs: cancellation, attempts, worker and heartbeat

Revision ID: a3c1e5d2b7f4
Revises: f07d11135acb
Create Date: 2026-12-09 16:40:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3c1e5d2b7f4"
down_revision: str | Sequence[str] | None = "f07d11135acb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "runs",
        sa.Column(
            "cancel_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.add_column(
        "runs", sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False)
    )
    op.add_column("runs", sa.Column("worker_id", sa.String(length=255), nullable=True))
    op.add_column("runs", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_runs_status_created_at", "runs", ["status", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_runs_status_created_at", table_name="runs")
    op.drop_column("runs", "heartbeat_at")
    op.drop_column("runs", "worker_id")
    op.drop_column("runs", "attempts")
    op.drop_column("runs", "cancel_requested")
