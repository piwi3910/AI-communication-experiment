"""Database access: the entity models and how to reach the database."""

import functools
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy import Engine

DATABASE_URL_ENV = "ACE_DATABASE_URL"


def database_url() -> str:
    """The SQLAlchemy URL of the experiment database, from ``ACE_DATABASE_URL``.

    It is never a config-file value: the URL carries the password.
    """
    url = os.environ.get(DATABASE_URL_ENV)
    if not url:
        raise RuntimeError(
            f"{DATABASE_URL_ENV} is not set; it is the SQLAlchemy URL of the database, "
            "e.g. postgresql+psycopg://ace:PASSWORD@localhost:5432/ace"
        )
    return url


def agent_database_url() -> str | None:
    """The agent tools' own connection (role ``ace_agent``), if configured."""
    return os.environ.get("ACE_AGENT_DATABASE_URL") or None


def evaluator_database_url() -> str | None:
    """The evaluator's own connection (role ``ace_evaluator``), if configured."""
    return os.environ.get("ACE_EVALUATOR_DATABASE_URL") or None


@functools.cache
def shared_engine(url: str) -> "Engine":
    """The process's one engine for ``url``. Long-lived processes (the worker, the
    app) must use this instead of ``create_engine``: an engine keeps its pooled
    connections open until disposed, and the database is shared with other
    services, so a new engine per run leaks connections until the server refuses
    them. The pool stays small: a worker runs one run at a time."""
    from sqlalchemy import create_engine

    return create_engine(url, pool_size=2, max_overflow=4, pool_pre_ping=True, pool_recycle=1800)
