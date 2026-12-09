"""protocol event 'migrated': a protocol copied between competing populations (arm G)

Revision ID: f6c0e2a4b8d1
Revises: e4a8c2f6b1d9
Create Date: 2026-12-10 06:30:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "f6c0e2a4b8d1"
down_revision: str | Sequence[str] | None = "e4a8c2f6b1d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = (
    "kind IN ('proposed', 'quarantined', 'tested', 'failed', 'negotiated', "
    "'promotion_requested', 'evaluated', 'activated', 'rolled_back', 'rejected')"
)
NEW = (
    "kind IN ('proposed', 'quarantined', 'tested', 'failed', 'negotiated', "
    "'promotion_requested', 'evaluated', 'activated', 'rolled_back', 'rejected', 'migrated')"
)


def upgrade() -> None:
    op.drop_constraint(op.f("ck_protocol_events_kind_known"), "protocol_events", type_="check")
    op.create_check_constraint("kind_known", "protocol_events", NEW)


def downgrade() -> None:
    op.drop_constraint(op.f("ck_protocol_events_kind_known"), "protocol_events", type_="check")
    op.create_check_constraint("kind_known", "protocol_events", OLD)
