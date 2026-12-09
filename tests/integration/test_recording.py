"""Persisting an episode to PostgreSQL, inside a throwaway schema."""

from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import Connection, text
from sqlalchemy.orm import Session

from ace.agents import FileMemoryStore
from ace.config import Arm, load_config
from ace.episode import run_episode
from ace.recording import persist
from ace.store import FileStore

from .conftest import _alembic

pytestmark = pytest.mark.integration
MOCK = Path(__file__).parent.parent.parent / "examples" / "mock-episode.yaml"


async def test_episode_rows_are_written(
    scratch_schema: tuple[Connection, str], tmp_path: Path
) -> None:
    conn, schema = scratch_schema
    command.upgrade(_alembic(conn, schema), "head")
    conn.execute(text(f'SET search_path TO "{schema}"'))
    config = load_config(MOCK)
    store = FileStore(tmp_path / "a")
    result = await run_episode(
        config,
        arm=Arm.A,
        seed=1,
        store=store,
        memory=FileMemoryStore(tmp_path / "m"),
        experiment_id="exp",
    )
    with Session(bind=conn) as session:
        persist(session, config, result, store)
        session.flush()
        one = lambda q: conn.execute(text(q)).scalar_one()  # noqa: E731
        assert one("select config_hash from runs") == config.config_hash()
        assert one("select count(*) from messages") == 1
        assert one("select success from episodes") is True
        assert one("select count(*) from task_answers") == 1
        assert one("select count(*) from metrics where name = 'wire_bytes'") == 1
        assert one("select count(*) from metrics where provenance = 'estimated'") > 0
        assert one("select count(*) from artifacts") == 2
