"""run control: launch plans, pause, and an append-only run event log

- ``runs.plan``: what a launched run executes (arm label, split, task ids).
- ``runs.pause_requested`` and the status ``paused``.
- ``run_events``: submitted, pause/resume/cancel requested, paused, resumed,
  cancelled, episode and generation progress. Append-only (trigger).

Revision ID: e4a8c2f6b1d9
Revises: d2f6b8c0e4a7
Create Date: 2026-12-10 05:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e4a8c2f6b1d9"
down_revision: str | Sequence[str] | None = "d2f6b8c0e4a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "status IN ('pending', 'running', 'succeeded', 'failed', 'cancelled')"
NEW = "status IN ('pending', 'running', 'paused', 'succeeded', 'failed', 'cancelled')"
KINDS = (
    "'submitted', 'pause_requested', 'paused', 'resume_requested', 'resumed', "
    "'cancel_requested', 'cancelled', 'episode', 'generation', 'finished'"
)


def upgrade() -> None:
    op.add_column("runs", sa.Column("plan", postgresql.JSONB(), nullable=True))
    op.add_column(
        "runs",
        sa.Column("pause_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.drop_constraint(op.f("ck_runs_status_known"), "runs", type_="check")
    op.create_check_constraint(op.f("ck_runs_status_known"), "runs", NEW)
    op.create_table(
        "run_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("detail", postgresql.JSONB(), server_default=sa.text("'{}'"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(f"kind IN ({KINDS})", name=op.f("ck_run_events_kind_known")),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], name=op.f("fk_run_events_run_id_runs")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_run_events")),
    )
    op.create_index("ix_run_events_run_id_id", "run_events", ["run_id", "id"])
    op.execute(
        "CREATE TRIGGER run_events_append_only BEFORE UPDATE OR DELETE ON run_events "
        "FOR EACH ROW EXECUTE FUNCTION append_only()"
    )


def downgrade() -> None:
    op.drop_table("run_events")
    op.drop_constraint(op.f("ck_runs_status_known"), "runs", type_="check")
    op.create_check_constraint(op.f("ck_runs_status_known"), "runs", OLD)
    op.drop_column("runs", "pause_requested")
    op.drop_column("runs", "plan")
