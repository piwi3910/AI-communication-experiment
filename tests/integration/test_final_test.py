"""The final test set opens only for a frozen run (needs PostgreSQL)."""

import uuid

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from ace.db.models import Experiment, Run
from ace.evaluator.final_test import RunNotFrozen, freeze_run, open_final_test
from ace.tasks.splits import SplitPlan, build_splits

pytestmark = pytest.mark.integration


def _run(engine: Engine) -> uuid.UUID:
    with Session(engine) as s, s.begin():
        e = Experiment(id=uuid.uuid4(), name="x", config={}, config_hash="h")
        s.add(e)
        s.flush()
        r = Run(
            id=uuid.uuid4(),
            experiment_id=e.id,
            arm="A",
            seed=1,
            config_hash="h",
            idempotency_key=uuid.uuid4().hex,
        )
        s.add(r)
        return r.id


def test_final_test_stays_sealed_until_the_run_is_frozen(migrated_engine: Engine) -> None:
    splits = build_splits(SplitPlan("referential", 10, 5, 6, seed=1))
    run_id = _run(migrated_engine)
    with Session(migrated_engine) as s, pytest.raises(RunNotFrozen):
        open_final_test(s, splits, run_id)
    with Session(migrated_engine) as s, s.begin():
        freeze_run(s, run_id)
    with Session(migrated_engine) as s:
        assert len(open_final_test(s, splits, run_id)) == 6


def test_freezing_is_one_way(migrated_engine: Engine) -> None:
    run_id = _run(migrated_engine)
    with Session(migrated_engine) as s, s.begin():
        freeze_run(s, run_id)
        first = s.get(Run, run_id)
        assert first is not None
        stamp = first.frozen_at
    with Session(migrated_engine) as s, s.begin():
        freeze_run(s, run_id)
        again = s.get(Run, run_id)
        assert again is not None and again.frozen_at == stamp
