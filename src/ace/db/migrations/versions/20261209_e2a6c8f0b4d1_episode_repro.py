"""episodes.repro: reproducibility metadata on every episode

New episodes must carry it with every required section. Episodes recorded before
this revision have none; the check is added NOT VALID so they are kept as they
were rather than backfilled with guesses.

Revision ID: e2a6c8f0b4d1
Revises: d5f1b3a7e9c2
Create Date: 2026-12-09 21:40:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e2a6c8f0b4d1"
down_revision: str | Sequence[str] | None = "d5f1b3a7e9c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "episodes", sa.Column("repro", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.execute(
        "ALTER TABLE episodes ADD CONSTRAINT ck_episodes_repro_complete CHECK ("
        "repro IS NOT NULL AND repro ?& ARRAY['config_hash', 'models', 'seeds', "
        "'hardware', 'protocol', 'task']) NOT VALID"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_episodes_repro_complete"), "episodes", type_="check")
    op.drop_column("episodes", "repro")
