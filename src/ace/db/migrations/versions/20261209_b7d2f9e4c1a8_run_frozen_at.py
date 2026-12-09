"""runs.frozen_at: when a run's protocol became final

Revision ID: b7d2f9e4c1a8
Revises: a3c1e5d2b7f4
Create Date: 2026-12-09 18:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d2f9e4c1a8"
down_revision: str | Sequence[str] | None = "a3c1e5d2b7f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "frozen_at")
