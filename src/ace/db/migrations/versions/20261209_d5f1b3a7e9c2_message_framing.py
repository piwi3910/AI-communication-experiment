"""messages: framing bytes, codec and outcome; wire bytes need not exceed raw bytes

A compressing codec (arm C) can send fewer bytes than the raw payload, so the old
check wire_bytes >= raw_bytes was wrong. What always holds is that the framing is
part of what is sent: wire_bytes >= framing_bytes >= 0.

Revision ID: d5f1b3a7e9c2
Revises: c4e8a1f6d3b2
Create Date: 2026-12-09 20:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d5f1b3a7e9c2"
down_revision: str | Sequence[str] | None = "c4e8a1f6d3b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_messages_wire_includes_payload"), "messages", type_="check")
    op.add_column(
        "messages",
        sa.Column("framing_bytes", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "messages",
        sa.Column("codec", sa.String(length=64), server_default="text", nullable=False),
    )
    op.add_column(
        "messages",
        sa.Column("outcome", sa.String(length=16), server_default="delivered", nullable=False),
    )
    op.create_check_constraint(
        "wire_includes_framing", "messages", "framing_bytes >= 0 AND wire_bytes >= framing_bytes"
    )
    op.create_check_constraint("outcome_known", "messages", "outcome IN ('delivered', 'truncated')")


def downgrade() -> None:
    op.drop_constraint(op.f("ck_messages_outcome_known"), "messages", type_="check")
    op.drop_constraint(op.f("ck_messages_wire_includes_framing"), "messages", type_="check")
    op.drop_column("messages", "outcome")
    op.drop_column("messages", "codec")
    op.drop_column("messages", "framing_bytes")
    op.create_check_constraint("wire_includes_payload", "messages", "wire_bytes >= raw_bytes")
