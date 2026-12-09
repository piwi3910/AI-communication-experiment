"""Migrations against a real PostgreSQL, inside a throwaway schema.

Runs when ACE_TEST_DATABASE_URL is set; skipped otherwise, so the unit suite needs
no database.
"""

import pytest
from alembic import command
from sqlalchemy import Connection, Engine, inspect, text
from sqlalchemy.exc import IntegrityError

from ace.db.models import Base

from .conftest import _alembic

pytestmark = pytest.mark.integration


def _tables(conn: Connection, schema: str) -> set[str]:
    return set(inspect(conn).get_table_names(schema=schema))


def test_upgrade_creates_every_table_and_downgrade_removes_them(
    scratch_schema: tuple[Connection, str],
) -> None:
    conn, schema = scratch_schema
    config = _alembic(conn, schema)

    command.upgrade(config, "head")
    assert set(Base.metadata.tables) <= _tables(conn, schema)

    command.downgrade(config, "base")
    assert _tables(conn, schema) <= {"alembic_version"}


def test_a_missing_metric_cannot_pretend_to_be_zero(
    scratch_schema: tuple[Connection, str],
) -> None:
    conn, schema = scratch_schema
    command.upgrade(_alembic(conn, schema), "head")
    conn.execute(text(f'SET search_path TO "{schema}"'))
    experiment = conn.execute(
        text(
            "INSERT INTO experiments (name, config, config_hash) "
            "VALUES ('e', '{}', 'h') RETURNING id"
        )
    ).scalar_one()
    run = conn.execute(
        text(
            "INSERT INTO runs (experiment_id, arm, seed, idempotency_key, config_hash) "
            "VALUES (:e, 'A', 1, 'k', 'h') RETURNING id"
        ),
        {"e": experiment},
    ).scalar_one()
    with pytest.raises(IntegrityError):
        conn.execute(
            text(
                "INSERT INTO metrics (run_id, name, value, unit, provenance) "
                "VALUES (:r, 'tokens', 0, 'tokens', 'missing')"
            ),
            {"r": run},
        )


def test_migration_state_reports_head_after_upgrade(migrated_engine: Engine) -> None:
    from ace.web import migration_state

    assert migration_state(migrated_engine).up_to_date
