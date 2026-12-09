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
        assert one("select action->>'id' from episodes") == result.choice
        assert one("select count(*) from scores") == 0  # recording never scores
        assert one("select count(*) from task_answers") == 1
        assert one("select count(*) from metrics where name = 'wire_bytes'") == 1
        assert one("select count(*) from metrics where provenance = 'estimated'") > 0
        assert one("select count(*) from artifacts") == 2


async def test_the_evaluator_scores_the_recorded_episode(
    scratch_schema: tuple[Connection, str], tmp_path: Path
) -> None:
    import uuid

    from ace.evaluator.service import score_episode

    conn, schema = scratch_schema
    command.upgrade(_alembic(conn, schema), "head")
    conn.execute(text(f'SET search_path TO "{schema}"'))
    config = load_config(MOCK)
    store = FileStore(tmp_path / "a")
    result = await run_episode(
        config,
        arm=Arm.A,
        seed=2,
        store=store,
        memory=FileMemoryStore(tmp_path / "m"),
        experiment_id="exp",
    )
    with Session(bind=conn) as session:
        persist(session, config, result, store)
        session.flush()
        conn.execute(text("SET ROLE ace_evaluator"))
        score = score_episode(session, uuid.UUID(result.episode_id))
        session.flush()
        conn.execute(text("RESET ROLE"))
        assert score.success is result.success is True
        row = conn.execute(text("select success, accuracy, scorer from scores")).one()
        assert tuple(row) == (True, 1.0, "ace-evaluator-1")


@pytest.mark.parametrize("arm", [Arm.CONTROL, Arm.B, Arm.C])
async def test_every_baseline_arm_persists(
    scratch_schema: tuple[Connection, str], tmp_path: Path, arm: Arm
) -> None:
    from ace.config import parse_config

    conn, schema = scratch_schema
    command.upgrade(_alembic(conn, schema), "head")
    conn.execute(text(f'SET search_path TO "{schema}"'))
    data = load_config(MOCK).resolved()
    data["task"]["family"] = "record"
    config = parse_config(data)
    store = FileStore(tmp_path / "a")
    result = await run_episode(
        config,
        arm=arm,
        seed=3,
        store=store,
        memory=FileMemoryStore(tmp_path / "m"),
        experiment_id="exp",
    )
    with Session(bind=conn) as session:
        persist(session, config, result, store)
        session.flush()
        rows = conn.execute(
            text("select raw_bytes, wire_bytes, framing_bytes, codec from messages")
        ).all()
        assert len(rows) == len(result.messages)
        for raw, wire, framing, codec in rows:
            assert wire >= framing >= 3 and raw > 0
            assert codec == ("text" if arm is not Arm.C else "msgpack+zstd")
        rejected = conn.execute(
            text("select value from metrics where name = 'rejected_sends'")
        ).scalar_one()
        assert rejected == len(result.rejected)


async def test_a_matched_run_records_one_experiment_with_shared_tasks(
    scratch_schema: tuple[Connection, str], tmp_path: Path
) -> None:
    from ace.matched import entries_for, run_matched
    from ace.recording import Recorder

    conn, schema = scratch_schema
    command.upgrade(_alembic(conn, schema), "head")
    conn.execute(text(f'SET search_path TO "{schema}"'))
    config = load_config(MOCK.parent / "mock-baselines.yaml")
    store = FileStore(tmp_path / "a")
    done = []
    entries = entries_for(config)
    await run_matched(
        entries,
        store=store,
        memory=FileMemoryStore(tmp_path / "m"),
        limit=3,
        on_episode=lambda e, t, r: done.append((e, t, r)),
    )
    with Session(bind=conn) as session:
        recorder = Recorder(session, config, store)
        for e, t, r in done:
            recorder.episode(r, split_task=t, config=e.config, label=e.label)
        session.flush()
        one = lambda q: conn.execute(text(q)).scalar_one()  # noqa: E731
        assert one("select count(*) from experiments") == 1
        assert one("select count(*) from runs") == len(entries) * len(config.seeds)
        assert one("select count(*) from tasks") == 3
        assert one("select count(*) from task_answers") == 3
        assert one("select count(distinct split) from tasks") == 1
        assert one("select count(*) from episodes") == len(done)
        # each C variant's run is stamped with its own config hash
        assert one("select count(distinct config_hash) from runs where arm = 'C'") == 2


async def test_every_recorded_episode_carries_complete_repro_metadata(
    scratch_schema: tuple[Connection, str], tmp_path: Path
) -> None:
    from sqlalchemy.exc import IntegrityError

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
        keys = conn.execute(text("select jsonb_object_keys(repro) from episodes")).scalars()
        assert {"config_hash", "models", "seeds", "hardware", "protocol", "task"} <= set(keys)
    with pytest.raises(IntegrityError), conn.begin_nested():
        conn.execute(
            text(
                "insert into episodes (id, run_id, task_id) "
                "select gen_random_uuid(), run_id, task_id from episodes limit 1"
            )
        )
