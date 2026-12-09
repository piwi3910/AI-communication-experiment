"""Fixtures for tests against a real PostgreSQL at ACE_TEST_DATABASE_URL."""

import os
import uuid
from collections.abc import Iterator

import pytest
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, text

URL = os.environ.get("ACE_TEST_DATABASE_URL")

CREATE_ROLES = """
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ace_agent') THEN
    CREATE ROLE ace_agent NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ace_evaluator') THEN
    CREATE ROLE ace_evaluator NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ace_test_controller') THEN
    CREATE ROLE ace_test_controller NOLOGIN;
  END IF;
END $$
"""


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    # One engine for the whole run: connections stay pooled instead of closing
    # after each test, which also keeps a kubectl port-forward alive.
    if not URL:
        pytest.skip("ACE_TEST_DATABASE_URL is not set")
    engine = create_engine(URL)
    with engine.begin() as conn:  # cluster-wide roles the migrations grant to
        conn.execute(text(CREATE_ROLES))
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


@pytest.fixture
def migrated_engine(engine: Engine) -> Iterator[Engine]:
    """An engine whose connections all use a fresh, fully migrated schema."""
    from alembic import command

    schema = f"test_{uuid.uuid4().hex[:12]}"
    with engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.commit()
        command.upgrade(_alembic(conn, schema), "head")
        conn.commit()
    assert URL is not None
    scoped = create_engine(URL, connect_args={"options": f"-c search_path={schema}"})
    try:
        yield scoped
    finally:
        scoped.dispose()
        with engine.connect() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            conn.commit()
