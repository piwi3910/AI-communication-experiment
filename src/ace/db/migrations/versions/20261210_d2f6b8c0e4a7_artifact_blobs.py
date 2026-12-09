"""artifact_blobs: the bytes of content-addressed artifacts, in PostgreSQL

Kubernetes Jobs and the app share no filesystem, so artifacts (traces, codec
sources, message frames) live here, addressed by SHA-256 and never overwritten.
Only the owner (controller) role reads or writes them; agents and the evaluator
have no access (traces hold agents' contexts; agent tools read protocol sources
through the platform, scoped by population).

Revision ID: d2f6b8c0e4a7
Revises: c1e5a7b9d3f6
Create Date: 2026-12-10 04:10:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2f6b8c0e4a7"
down_revision: str | Sequence[str] | None = "c1e5a7b9d3f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "artifact_blobs",
        sa.Column("hash", sa.String(length=64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "hash ~ '^[0-9a-f]{64}$'", name=op.f("ck_artifact_blobs_hash_is_sha256")
        ),
        sa.PrimaryKeyConstraint("hash", name=op.f("pk_artifact_blobs")),
    )
    op.execute(
        "CREATE TRIGGER artifact_blobs_immutable BEFORE UPDATE OR DELETE ON artifact_blobs "
        "FOR EACH ROW EXECUTE FUNCTION append_only()"
    )


def downgrade() -> None:
    op.drop_table("artifact_blobs")
