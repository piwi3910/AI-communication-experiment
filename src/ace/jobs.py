"""Runs as idempotent, cancellable, recoverable jobs, coordinated through PostgreSQL.

- ``submit`` creates a run once per idempotency key; resubmitting returns the
  existing run.
- ``Worker.run_once`` claims the oldest pending run with ``FOR UPDATE SKIP LOCKED``,
  so two workers never take the same run, executes it, and heartbeats while it does.
- ``request_cancel`` cancels a pending run at once and asks a running one to stop;
  the executor checks between episodes and the run ends ``cancelled``.
- ``recover`` finds runs whose worker stopped heartbeating (a crash or restart):
  each goes back to pending to be resumed, or is marked failed once its attempts
  are used up. No run is left ``running`` forever.

Database calls are synchronous SQLAlchemy run in a thread, so the executor (which
talks to models) stays async.
"""

import asyncio
import socket
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import Engine, Interval, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ace.db.models import Run


@dataclass(frozen=True)
class RunSpec:
    experiment_id: uuid.UUID
    arm: str
    seed: int
    config_hash: str
    idempotency_key: str


class Cancelled(Exception):
    """Raised by ``CancelToken.check`` when the run was asked to stop."""


class CancelToken:
    def __init__(self, engine: Engine, run_id: uuid.UUID) -> None:
        self._engine = engine
        self.run_id = run_id

    def _requested(self) -> bool:
        with Session(self._engine) as s:
            return bool(s.scalar(select(Run.cancel_requested).where(Run.id == self.run_id)))

    async def check(self) -> None:
        """Call between units of work; raises ``Cancelled`` if a stop was requested."""
        if await asyncio.to_thread(self._requested):
            raise Cancelled


Executor = Callable[[Run, CancelToken], Awaitable[None]]


def submit(engine: Engine, spec: RunSpec) -> tuple[uuid.UUID, bool]:
    """Create the run unless its idempotency key exists. Returns (run id, created)."""
    with Session(engine) as s, s.begin():
        created = s.scalar(
            insert(Run)
            .values(
                experiment_id=spec.experiment_id,
                arm=spec.arm,
                seed=spec.seed,
                config_hash=spec.config_hash,
                idempotency_key=spec.idempotency_key,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(Run.id)
        )
        if created is not None:
            return created, True
        existing = s.scalar(select(Run.id).where(Run.idempotency_key == spec.idempotency_key))
        assert existing is not None
        return existing, False


def request_cancel(engine: Engine, run_id: uuid.UUID) -> str:
    """Cancel a pending run now; flag a running one. Returns the run's status."""
    with Session(engine) as s, s.begin():
        s.execute(
            update(Run)
            .where(Run.id == run_id, Run.status == "pending")
            .values(
                status="cancelled",
                cancel_requested=True,
                finished_at=func.now(),
                error="cancelled before it started",
            )
        )
        s.execute(
            update(Run)
            .where(Run.id == run_id, Run.status == "running")
            .values(cancel_requested=True)
        )
        status = s.scalar(select(Run.status).where(Run.id == run_id))
        return str(status)


def recover(engine: Engine, stale_after: timedelta, max_attempts: int = 3) -> dict[str, int]:
    """Requeue or fail runs whose worker stopped heartbeating."""
    cutoff = func.now() - literal(stale_after, Interval)
    stale = (Run.status == "running") & (Run.heartbeat_at < cutoff)
    with Session(engine) as s, s.begin():
        failed = s.execute(
            update(Run)
            .where(stale, Run.attempts >= max_attempts)
            .values(
                status="failed",
                finished_at=func.now(),
                worker_id=None,
                error=f"worker lost; gave up after {max_attempts} attempts",
            )
            .returning(Run.id)
        ).all()
        requeued = s.execute(
            update(Run)
            .where(stale, Run.attempts < max_attempts)
            .values(status="pending", worker_id=None)
            .returning(Run.id)
        ).all()
    return {"requeued": len(requeued), "failed": len(failed)}


class Worker:
    def __init__(
        self,
        engine: Engine,
        execute: Executor,
        *,
        worker_id: str | None = None,
        heartbeat_seconds: float = 10.0,
    ) -> None:
        self.engine = engine
        self.execute = execute
        self.worker_id = worker_id or f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"
        self.heartbeat_seconds = heartbeat_seconds

    def _claim(self) -> Run | None:
        with Session(self.engine, expire_on_commit=False) as s, s.begin():
            candidate = (
                select(Run.id)
                .where(Run.status == "pending")
                .order_by(Run.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
                .scalar_subquery()
            )
            return s.scalar(
                update(Run)
                .where(Run.id == candidate)
                .values(
                    status="running",
                    worker_id=self.worker_id,
                    attempts=Run.attempts + 1,
                    started_at=func.coalesce(Run.started_at, func.now()),
                    heartbeat_at=func.now(),
                )
                .returning(Run)
            )

    def _beat(self, run_id: uuid.UUID) -> None:
        with Session(self.engine) as s, s.begin():
            s.execute(
                update(Run)
                .where(Run.id == run_id, Run.worker_id == self.worker_id)
                .values(heartbeat_at=func.now())
            )

    def _finish(self, run_id: uuid.UUID, status: str, error: str | None) -> None:
        with Session(self.engine) as s, s.begin():
            s.execute(
                update(Run)
                .where(Run.id == run_id, Run.worker_id == self.worker_id)
                .values(status=status, error=error, finished_at=func.now())
            )

    async def _heartbeat(self, run_id: uuid.UUID) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            await asyncio.to_thread(self._beat, run_id)

    async def run_once(self) -> uuid.UUID | None:
        """Claim and execute one pending run. Returns its id, or None if none waited."""
        run = await asyncio.to_thread(self._claim)
        if run is None:
            return None
        beat = asyncio.create_task(self._heartbeat(run.id))
        try:
            await self.execute(run, CancelToken(self.engine, run.id))
        except Cancelled:
            await asyncio.to_thread(self._finish, run.id, "cancelled", "cancelled by request")
        except Exception as e:
            await asyncio.to_thread(self._finish, run.id, "failed", f"{type(e).__name__}: {e}")
        else:
            await asyncio.to_thread(self._finish, run.id, "succeeded", None)
        finally:
            beat.cancel()
        return run.id
