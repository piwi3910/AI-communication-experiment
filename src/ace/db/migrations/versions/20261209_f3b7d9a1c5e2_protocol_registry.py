"""protocol registry: immutable versions, append-only events, evaluator-only activation

- protocol_versions: content is immutable and rows are never deleted; only status
  changes, and only the evaluator role may set status 'active'. Version hashes are
  unique per population (the same codec may evolve in two populations).
- protocol_events: append-only history of every version.
- active_protocols: one row per population naming its active version; only the
  evaluator role may write it, so only the promotion path activates anything.
- Agents (ace_agent) may propose: insert versions (never active), artifacts and
  events; they cannot update or delete anything.

Revision ID: f3b7d9a1c5e2
Revises: e2a6c8f0b4d1
Create Date: 2026-12-09 23:10:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f3b7d9a1c5e2"
down_revision: str | Sequence[str] | None = "e2a6c8f0b4d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

VERSION_GUARD = """
CREATE FUNCTION protocol_version_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'protocol versions are never deleted'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF NEW.status = 'active' THEN
      RAISE EXCEPTION 'a version is never created active; only promotion activates it'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.id, NEW.population_id, NEW.parent_id, NEW.version_hash, NEW.abi_version,
      NEW.source_artifact_hash, NEW.dictionary_artifact_hash, NEW.schema,
      NEW.compatibility, NEW.rationale, NEW.proposed_by_agent_id, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.population_id, OLD.parent_id, OLD.version_hash, OLD.abi_version,
      OLD.source_artifact_hash, OLD.dictionary_artifact_hash, OLD.schema,
      OLD.compatibility, OLD.rationale, OLD.proposed_by_agent_id, OLD.created_at) THEN
    RAISE EXCEPTION 'protocol versions are immutable; propose a new version'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.status = 'active' AND OLD.status <> 'active'
     AND NOT pg_has_role(current_user, 'ace_evaluator', 'MEMBER') THEN
    RAISE EXCEPTION 'only the evaluator activates a protocol version'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END $$
"""

APPEND_ONLY = """
CREATE FUNCTION append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
END $$
"""


def upgrade() -> None:
    op.drop_constraint(
        op.f("uq_protocol_versions_version_hash"), "protocol_versions", type_="unique"
    )
    op.create_unique_constraint(
        op.f("uq_protocol_versions_population_id"),
        "protocol_versions",
        ["population_id", "version_hash"],
    )
    op.add_column(
        "protocol_versions",
        sa.Column("abi_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )
    op.add_column(
        "protocol_versions",
        sa.Column("rationale", sa.Text(), server_default="", nullable=False),
    )
    op.add_column("protocol_versions", sa.Column("proposed_by_agent_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_protocol_versions_proposed_by_agent_id_agents"),
        "protocol_versions",
        "agents",
        ["proposed_by_agent_id"],
        ["id"],
    )
    op.create_table(
        "protocol_events",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("protocol_version_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('proposed', 'quarantined', 'tested', 'failed', 'negotiated', "
            "'evaluated', 'activated', 'rolled_back', 'rejected')",
            name=op.f("ck_protocol_events_kind_known"),
        ),
        sa.ForeignKeyConstraint(
            ["protocol_version_id"],
            ["protocol_versions.id"],
            name=op.f("fk_protocol_events_protocol_version_id_protocol_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_protocol_events")),
        sa.UniqueConstraint("seq", name=op.f("uq_protocol_events_seq")),
    )
    op.create_table(
        "active_protocols",
        sa.Column("population_id", sa.Uuid(), nullable=False),
        sa.Column("protocol_version_id", sa.Uuid(), nullable=False),
        sa.Column(
            "activated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["population_id"],
            ["populations.id"],
            name=op.f("fk_active_protocols_population_id_populations"),
        ),
        sa.ForeignKeyConstraint(
            ["protocol_version_id"],
            ["protocol_versions.id"],
            name=op.f("fk_active_protocols_protocol_version_id_protocol_versions"),
        ),
        sa.PrimaryKeyConstraint("population_id", name=op.f("pk_active_protocols")),
    )

    op.execute(VERSION_GUARD)
    op.execute(
        "CREATE TRIGGER protocol_versions_guard BEFORE INSERT OR UPDATE OR DELETE "
        "ON protocol_versions FOR EACH ROW EXECUTE FUNCTION protocol_version_guard()"
    )
    op.execute(APPEND_ONLY)
    op.execute(
        "CREATE TRIGGER protocol_events_append_only BEFORE UPDATE OR DELETE "
        "ON protocol_events FOR EACH ROW EXECUTE FUNCTION append_only()"
    )
    op.execute(
        "CREATE TRIGGER active_protocols_only_evaluator BEFORE INSERT OR UPDATE OR DELETE "
        "ON active_protocols FOR EACH ROW EXECUTE FUNCTION only_evaluator_writes()"
    )

    op.execute("GRANT INSERT ON protocol_versions, artifacts TO ace_agent")
    op.execute("GRANT SELECT, INSERT ON protocol_events TO ace_agent")
    op.execute("GRANT SELECT ON active_protocols TO ace_agent")
    op.execute("GRANT SELECT, INSERT ON protocol_events TO ace_evaluator")
    op.execute("GRANT UPDATE (status) ON protocol_versions TO ace_evaluator")
    op.execute("GRANT SELECT, INSERT, UPDATE ON active_protocols TO ace_evaluator")
    op.execute("GRANT SELECT ON populations TO ace_agent, ace_evaluator")


def downgrade() -> None:
    op.execute("REVOKE ALL ON populations FROM ace_agent, ace_evaluator")
    op.execute("REVOKE ALL ON active_protocols, protocol_events FROM ace_agent, ace_evaluator")
    op.execute("REVOKE INSERT ON protocol_versions, artifacts FROM ace_agent")
    op.execute("REVOKE UPDATE (status) ON protocol_versions FROM ace_evaluator")
    op.execute("DROP TRIGGER protocol_versions_guard ON protocol_versions")
    op.execute("DROP FUNCTION protocol_version_guard()")
    op.drop_table("active_protocols")
    op.drop_table("protocol_events")
    op.execute("DROP FUNCTION append_only()")
    op.drop_constraint(
        op.f("fk_protocol_versions_proposed_by_agent_id_agents"),
        "protocol_versions",
        type_="foreignkey",
    )
    op.drop_column("protocol_versions", "proposed_by_agent_id")
    op.drop_column("protocol_versions", "rationale")
    op.drop_column("protocol_versions", "abi_version")
    op.drop_constraint(
        op.f("uq_protocol_versions_population_id"), "protocol_versions", type_="unique"
    )
    op.create_unique_constraint(
        op.f("uq_protocol_versions_version_hash"), "protocol_versions", ["version_hash"]
    )
