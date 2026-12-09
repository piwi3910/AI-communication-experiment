"""Final-test and probe variants of a launched experiment (mock models)."""

import functools
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session

from ace import analysis, jobs
from ace.config import load_config
from ace.db import models as m
from ace.launch import execute, launch, launch_variants
from ace.probes import Probe

from .conftest import URL

pytestmark = pytest.mark.integration
CONFIG = Path(__file__).parent.parent.parent / "examples" / "mock-baselines.yaml"


@pytest.fixture
def evaluator(migrated_engine: Engine) -> Iterator[Engine]:
    with migrated_engine.connect() as c:
        schema = c.execute(text("select current_schema()")).scalar_one()
    assert URL is not None
    engine = create_engine(
        URL, connect_args={"options": f"-c search_path={schema} -c role=ace_evaluator"}
    )
    yield engine
    engine.dispose()


async def _drain(engine: Engine, evaluator: Engine) -> None:
    worker = jobs.Worker(engine, functools.partial(execute, evaluator=evaluator))
    while await worker.run_once() is not None:
        pass


async def test_final_test_and_probes_are_reported_apart(
    migrated_engine: Engine, evaluator: Engine
) -> None:
    config = load_config(CONFIG)
    eid = launch(migrated_engine, config, labels=["A", "C:msgpack"], limit=3)
    await _drain(migrated_engine, evaluator)
    with pytest.raises(ValueError, match="no experiment"):
        launch_variants(migrated_engine, uuid.uuid4())
    with pytest.raises(ValueError, match="no finished base runs"):
        launch_variants(migrated_engine, eid, labels=["B"])
    created = launch_variants(
        migrated_engine,
        eid,
        probes=[Probe("corrupt", 0.2), Probe("version_mismatch")],
        final_test=True,
        limit=6,
    )
    # per base run: corrupt + test; version mismatch only for arm C
    assert len(created) == len(config.seeds) * (2 + 2 + 1)
    await _drain(migrated_engine, evaluator)
    with Session(migrated_engine) as s:
        failed = s.execute(
            select(m.Run.idempotency_key, m.Run.error).where(
                m.Run.experiment_id == eid, m.Run.status != "succeeded"
            )
        ).all()
        assert not failed, failed
        frozen = s.scalars(
            select(m.Run.frozen_at).where(
                m.Run.experiment_id == eid, m.Run.plan["variant"].is_(None)
            )
        ).all()
        assert frozen and all(f is not None for f in frozen)  # base runs frozen for the test
        rows = analysis.episode_rows(s, eid)
    assert [a.label for a in analysis.summarize(rows)] == ["A", "C:msgpack"]
    gen = {g["label"]: g for g in analysis.generalization(rows)}
    assert set(gen) == {"A", "C:msgpack"}
    assert gen["A"]["test_held_out"]["episodes"] > 0  # referential: held-out combinations
    assert gen["A"]["test_in_distribution"]["episodes"] > 0
    rob = {(x["label"], x["probe"]): x for x in analysis.robustness(rows)}
    assert set(rob) == {
        ("A", "corrupt-0.2"),
        ("C:msgpack", "corrupt-0.2"),
        ("C:msgpack", "version-mismatch"),
    }
    assert rob[("C:msgpack", "version-mismatch")]["undecodable_rate"] is not None
    assert rob[("A", "corrupt-0.2")]["difference"]["pairs"] == 3 * len(config.seeds)


async def test_an_observer_decodes_a_runs_messages_from_examples(
    migrated_engine: Engine, evaluator: Engine
) -> None:
    config = load_config(CONFIG)
    eid = launch(migrated_engine, config, labels=["control", "A", "C:msgpack"], limit=5)
    await _drain(migrated_engine, evaluator)
    created = launch_variants(migrated_engine, eid, observer_examples=2)
    assert len(created) == 2 * len(config.seeds)  # control has no messages to observe
    await _drain(migrated_engine, evaluator)
    with Session(migrated_engine) as s:
        rows = analysis.episode_rows(s, eid)
        statuses = set(s.scalars(select(m.Run.status).where(m.Run.experiment_id == eid)))
    assert statuses == {"succeeded"}
    obs = {o["label"]: o for o in analysis.observer(rows)}
    assert set(obs) == {"A", "C:msgpack"}
    for o in obs.values():  # 5 tasks, 2 examples: 3 tests per seed, all scored
        assert o["observer"]["episodes"] == 3 * len(config.seeds)
        assert o["difference"]["pairs"] == 3 * len(config.seeds)
    observed = [r for r in rows if r["label"].endswith("@observer")]
    assert all(r["metrics"]["bytes.wire"] == 0 for r in observed)  # it sends nothing
