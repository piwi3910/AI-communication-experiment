"""Alembic environment. The URL comes from ACE_DATABASE_URL, never from a file.

A caller may set ``config.attributes["schema"]`` to run every migration inside one
PostgreSQL schema, version table included. The integration tests use this to
migrate a throwaway schema instead of the real one.
"""

from alembic import context
from sqlalchemy import Connection, create_engine, text

from ace.db import database_url
from ace.db.models import Base

config = context.config
target_metadata = Base.metadata


def run_migrations_online() -> None:
    schema = config.attributes.get("schema")
    connection = config.attributes.get("connection")
    if connection is None:
        engine = create_engine(database_url())
        with engine.connect() as conn:
            _run(conn, schema)
        engine.dispose()
    else:
        _run(connection, schema)


def _run(connection: Connection, schema: str | None) -> None:
    if schema:
        connection.execute(text(f'SET search_path TO "{schema}", public'))
        connection.commit()
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table_schema=schema,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    raise SystemExit("offline migrations are not supported; run against a database")
run_migrations_online()
