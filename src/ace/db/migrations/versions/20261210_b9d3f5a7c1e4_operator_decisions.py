"""operator decisions for manual promotion approval; evaluator reads negotiation

- operator_decisions: an operator's approve or decline of one pending evaluation.
  Written by the administrator (owner) role; agents have no access. The evaluator
  reads it and alone acts on it, so activation still happens only as the evaluator.
- proposals gain co_proposers: a joint proposal names its other authors, each of
  whom must accept it in negotiation before it can be promoted.
- The evaluator may read proposals and negotiations: a candidate a peer rejected
  is never activated, and negotiation bytes count in its amortized cost.

Revision ID: b9d3f5a7c1e4
Revises: a8c2e4f6b0d3
Create Date: 2026-12-10 01:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b9d3f5a7c1e4"
down_revision: str | Sequence[str] | None = "a8c2e4f6b0d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "operator_decisions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("evaluation_id", sa.Uuid(), nullable=False),
        sa.Column("decision", sa.String(length=8), nullable=False),
        sa.Column("operator", sa.String(length=255), nullable=False),
        sa.Column("note", sa.Text(), server_default="", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "decision IN ('approve', 'decline')", name=op.f("ck_operator_decisions_decision_known")
        ),
        sa.ForeignKeyConstraint(
            ["evaluation_id"],
            ["evaluations.id"],
            name=op.f("fk_operator_decisions_evaluation_id_evaluations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_operator_decisions")),
        sa.UniqueConstraint("evaluation_id", name=op.f("uq_operator_decisions_evaluation_id")),
    )
    op.add_column(
        "proposals",
        sa.Column(
            "co_proposers",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.execute("GRANT SELECT ON operator_decisions, proposals, negotiations TO ace_evaluator")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON proposals, negotiations FROM ace_evaluator")
    op.drop_column("proposals", "co_proposers")
    op.drop_table("operator_decisions")
