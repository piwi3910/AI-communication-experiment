"""generations: the archive of every evolution generation

One row per generation of a run's population: its seed and sampled training
tasks, the active version before and after, the evaluations it triggered, the
feedback released, what it spent, and (on the last one) why the loop stopped.
Written by the controller (owner role); agents cannot read it.

Revision ID: c1e5a7b9d3f6
Revises: b9d3f5a7c1e4
Create Date: 2026-12-10 02:40:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c1e5a7b9d3f6"
down_revision: str | Sequence[str] | None = "b9d3f5a7c1e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    jsonb = postgresql.JSONB(astext_type=sa.Text())
    op.create_table(
        "generations",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("population_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("seed", sa.BigInteger(), nullable=False),
        sa.Column("active_before_id", sa.Uuid(), nullable=True),
        sa.Column("active_after_id", sa.Uuid(), nullable=True),
        sa.Column("record", jsonb, nullable=False),
        sa.Column("stop_reason", sa.String(length=32), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "stop_reason IS NULL OR stop_reason IN "
            "('max_generations', 'budget', 'plateau', 'cancelled')",
            name=op.f("ck_generations_stop_reason_known"),
        ),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], name=op.f("fk_generations_run_id_runs")),
        sa.ForeignKeyConstraint(
            ["population_id"],
            ["populations.id"],
            name=op.f("fk_generations_population_id_populations"),
        ),
        sa.ForeignKeyConstraint(
            ["active_before_id"],
            ["protocol_versions.id"],
            name=op.f("fk_generations_active_before_id_protocol_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["active_after_id"],
            ["protocol_versions.id"],
            name=op.f("fk_generations_active_after_id_protocol_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_generations")),
        sa.UniqueConstraint(
            "run_id", "population_id", "number", name=op.f("uq_generations_run_id")
        ),
    )


def downgrade() -> None:
    op.drop_table("generations")
