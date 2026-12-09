"""isolate the evaluator: agent and evaluator roles, a scores table only the evaluator writes

Two database roles must exist before this runs (created out of band: CNPG managed
roles on kw, created by the test fixtures in CI):

- ``ace_agent``: what the agent-facing services connect as. It can read protocols
  and artifacts and exchange messages, proposals and negotiations. It cannot read
  tasks, answers, scores, evaluations or metrics, nor change runs or experiments
  (budgets live there).
- ``ace_evaluator``: reads tasks, answers, episodes and messages; it alone writes
  scores and evaluations. A trigger enforces that even against the owning role.

Revision ID: c4e8a1f6d3b2
Revises: b7d2f9e4c1a8
Create Date: 2026-12-09 19:10:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c4e8a1f6d3b2"
down_revision: str | Sequence[str] | None = "b7d2f9e4c1a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLES = ("ace_agent", "ace_evaluator")

GUARD = """
CREATE FUNCTION only_evaluator_writes() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NOT pg_has_role(current_user, 'ace_evaluator', 'MEMBER') THEN
    RAISE EXCEPTION 'only the evaluator writes %', TG_TABLE_NAME
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN COALESCE(NEW, OLD);
END $$
"""


def upgrade() -> None:
    conn = op.get_bind()
    present: set[str] = set(
        conn.scalars(
            sa.select(sa.column("rolname"))
            .select_from(sa.table("pg_roles"))
            .where(sa.column("rolname").in_(ROLES))
        )
    )
    missing = sorted(set(ROLES) - present)
    if missing:
        raise RuntimeError(
            f"database roles {missing} must exist before this migration: "
            "on kw they are CNPG managed roles (deploy/kw/README); tests create them"
        )

    op.create_table(
        "scores",
        sa.Column("episode_id", sa.Uuid(), nullable=False),
        sa.Column("success", sa.Boolean(), nullable=False),
        sa.Column("accuracy", sa.Double(), nullable=False),
        sa.Column("fields", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("scorer", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "accuracy >= 0 AND accuracy <= 1", name=op.f("ck_scores_accuracy_is_a_fraction")
        ),
        sa.ForeignKeyConstraint(
            ["episode_id"], ["episodes.id"], name=op.f("fk_scores_episode_id_episodes")
        ),
        sa.PrimaryKeyConstraint("episode_id", name=op.f("pk_scores")),
    )
    op.add_column(
        "episodes", sa.Column("action", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.drop_column("episodes", "success")

    op.execute(GUARD)
    # DDL takes no bind parameters, so every statement below is a literal.
    op.execute(
        "CREATE TRIGGER scores_only_evaluator BEFORE INSERT OR UPDATE OR DELETE "
        "ON scores FOR EACH ROW EXECUTE FUNCTION only_evaluator_writes()"
    )
    op.execute(
        "CREATE TRIGGER evaluations_only_evaluator BEFORE INSERT OR UPDATE OR DELETE "
        "ON evaluations FOR EACH ROW EXECUTE FUNCTION only_evaluator_writes()"
    )
    op.execute(
        "DO $$ BEGIN EXECUTE format('GRANT USAGE ON SCHEMA %I TO ace_agent, ace_evaluator', "
        "current_schema()); END $$"
    )
    op.execute("GRANT SELECT ON protocol_versions, artifacts TO ace_agent")
    op.execute("GRANT SELECT, INSERT ON messages, proposals, negotiations TO ace_agent")
    op.execute(
        "GRANT SELECT ON tasks, task_answers, episodes, messages, runs, protocol_versions, "
        "artifacts TO ace_evaluator"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON scores, evaluations TO ace_evaluator")


def downgrade() -> None:
    op.execute(
        "REVOKE ALL ON protocol_versions, artifacts, messages, proposals, negotiations "
        "FROM ace_agent"
    )
    op.execute(
        "REVOKE ALL ON tasks, task_answers, episodes, messages, runs, protocol_versions, "
        "artifacts FROM ace_evaluator"
    )
    op.execute(
        "DO $$ BEGIN EXECUTE format('REVOKE USAGE ON SCHEMA %I FROM ace_agent, ace_evaluator', "
        "current_schema()); END $$"
    )
    op.add_column("episodes", sa.Column("success", sa.Boolean(), nullable=True))
    op.drop_column("episodes", "action")
    op.drop_table("scores")
    op.execute("DROP TRIGGER evaluations_only_evaluator ON evaluations")
    op.execute("DROP FUNCTION only_evaluator_writes()")
