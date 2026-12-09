"""agent tools: promotion requests, approved feedback, agent directory

- protocol_events gains the kind 'promotion_requested', which agents write when
  they ask for independent evaluation; only the evaluator acts on it.
- approved_feedback: aggregates the evaluator chooses to release to a population.
  Only the evaluator writes it (trigger); agents read their population's rows.
- agents may read the agent directory (id, population, role), so a tool can
  check that a recipient or peer belongs to the caller's population.

Revision ID: a8c2e4f6b0d3
Revises: f3b7d9a1c5e2
Create Date: 2026-12-10 00:20:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a8c2e4f6b0d3"
down_revision: str | Sequence[str] | None = "f3b7d9a1c5e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_protocol_events_kind_known"), "protocol_events", type_="check")
    op.create_check_constraint(
        "kind_known",
        "protocol_events",
        "kind IN ('proposed', 'quarantined', 'tested', 'failed', 'negotiated', "
        "'promotion_requested', 'evaluated', 'activated', 'rolled_back', 'rejected')",
    )
    op.alter_column("protocol_events", "kind", type_=sa.String(length=24))
    op.create_table(
        "approved_feedback",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("population_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("aggregates", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["population_id"],
            ["populations.id"],
            name=op.f("fk_approved_feedback_population_id_populations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approved_feedback")),
    )
    op.execute(
        "CREATE TRIGGER approved_feedback_only_evaluator BEFORE INSERT OR UPDATE OR DELETE "
        "ON approved_feedback FOR EACH ROW EXECUTE FUNCTION only_evaluator_writes()"
    )
    op.execute("GRANT SELECT ON approved_feedback TO ace_agent")
    op.execute("GRANT SELECT, INSERT ON approved_feedback TO ace_evaluator")
    op.execute("GRANT SELECT (id, population_id, role) ON agents TO ace_agent")


def downgrade() -> None:
    op.execute("REVOKE SELECT (id, population_id, role) ON agents FROM ace_agent")
    op.drop_table("approved_feedback")
    op.drop_constraint(op.f("ck_protocol_events_kind_known"), "protocol_events", type_="check")
    op.alter_column("protocol_events", "kind", type_=sa.String(length=16))
    op.create_check_constraint(
        "kind_known",
        "protocol_events",
        "kind IN ('proposed', 'quarantined', 'tested', 'failed', 'negotiated', "
        "'evaluated', 'activated', 'rolled_back', 'rejected')",
    )
