"""The final test set: opened by the evaluator only, and only for a frozen run.

Repeated promotion decisions use the validation split. The final test is scored
once per run, after its protocol is final, so it never shapes what it measures.
Agents never receive this module's output; database-level isolation of hidden
tasks from agent credentials is enforced separately (ACE-35).
"""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ace.db.models import Run
from ace.tasks.splits import Splits, SplitTask


class RunNotFrozen(Exception):
    """The final test set was requested for a run whose protocol can still change."""


def freeze_run(session: Session, run_id: uuid.UUID) -> None:
    """Mark the run's protocol final. Freezing is one-way."""
    session.execute(
        update(Run).where(Run.id == run_id, Run.frozen_at.is_(None)).values(frozen_at=func.now())
    )


def open_final_test(session: Session, splits: Splits, run_id: uuid.UUID) -> list[SplitTask]:
    frozen = session.scalar(select(Run.frozen_at).where(Run.id == run_id))
    if frozen is None:
        raise RunNotFrozen(f"run {run_id} is not frozen; the final test set stays sealed")
    return splits.final_test._open()
