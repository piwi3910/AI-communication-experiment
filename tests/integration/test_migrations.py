"""Migrations against a real PostgreSQL, inside a throwaway schema.

Runs when ACE_TEST_DATABASE_URL is set; skipped otherwise, so the unit suite needs
no database.
"""

import os
import uuid
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from ace.db.models import Base

pytestmark = pytest.mark.integration

URL = os.environ.get("ACE_TEST_DATABASE_URL")


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    # One engine for the whole run: connections stay pooled instead of closing
    # after each test, which also keeps a kubectl port-forward alive.
    if not URL:
        pytest.skip("ACE_TEST_DATABASE_URL is not set")
    engine = create_engine(URL)
    yield engine
    engine.dispose()


@pytest.fixture
def scratch_schema(engine: Engine) -> Iterator[tuple[Connection, str]]:
    schema = f"test_{uuid.uuid4().hex[:12]}"
    with engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.commit()
        try:
            yield conn, schema
        finally:
            conn.rollback()
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            conn.commit()


def _alembic(conn: Connection, schema: str) -> Config:
    config = Config("alembic.ini")
    config.attributes["connection"] = conn
    config.attributes["schema"] = schema
    return config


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
