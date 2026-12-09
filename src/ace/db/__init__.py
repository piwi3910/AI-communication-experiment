"""Database access: the entity models and how to reach the database."""

import os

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
