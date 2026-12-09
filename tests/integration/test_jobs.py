"""Run jobs against a real PostgreSQL: idempotency, cancellation, recovery."""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session

from ace.db.models import Experiment, Run
from ace.jobs import CancelToken, RunSpec, Worker, recover, request_cancel, submit

pytestmark = pytest.mark.integration


def _experiment(engine: Engine) -> uuid.UUID:
    with Session(engine) as s, s.begin():
        e = Experiment(id=uuid.uuid4(), name="jobs", config={}, config_hash="h")
        s.add(e)
        return e.id


def _spec(exp: uuid.UUID, key: str, seed: int = 1) -> RunSpec:
    return RunSpec(experiment_id=exp, arm="A", seed=seed, config_hash="h", idempotency_key=key)


def _run(engine: Engine, run_id: uuid.UUID) -> Run:
    with Session(engine, expire_on_commit=False) as s:
        run = s.get(Run, run_id)
        assert run is not None
        return run


async def test_concurrent_resubmission_creates_one_run(migrated_engine: Engine) -> None:
    exp = _experiment(migrated_engine)
    results = await asyncio.gather(
        *(asyncio.to_thread(submit, migrated_engine, _spec(exp, "same")) for _ in range(10))
    )
    assert len({run_id for run_id, _ in results}) == 1
    assert sum(created for _, created in results) == 1
    with Session(migrated_engine) as s:
        assert s.scalar(select(func.count()).select_from(Run)) == 1


async def test_two_workers_never_take_the_same_run(migrated_engine: Engine) -> None:
    exp = _experiment(migrated_engine)
    ids = {submit(migrated_engine, _spec(exp, f"k{i}", i))[0] for i in range(4)}
    executed: list[uuid.UUID] = []

    async def execute(run: Run, _token: CancelToken) -> None:
        executed.append(run.id)
        await asyncio.sleep(0.05)

    workers = [Worker(migrated_engine, execute, worker_id=f"w{i}") for i in range(2)]
    while len(executed) < len(ids):
        await asyncio.gather(*(w.run_once() for w in workers))
    assert sorted(executed) == sorted(ids)
    assert all(_run(migrated_engine, i).status == "succeeded" for i in ids)


async def test_cancelling_a_running_run_stops_its_episodes(migrated_engine: Engine) -> None:
    exp = _experiment(migrated_engine)
    run_id, _ = submit(migrated_engine, _spec(exp, "long"))
    done: list[int] = []

    async def execute(_run: Run, token: CancelToken) -> None:
        for episode in range(200):
            await token.check()
            done.append(episode)
            if episode == 3:
                await asyncio.to_thread(request_cancel, migrated_engine, run_id)
            await asyncio.sleep(0.005)

    await Worker(migrated_engine, execute).run_once()
    run = _run(migrated_engine, run_id)
    assert run.status == "cancelled"
    assert run.error == "cancelled by request"
    assert len(done) == 4


async def test_cancelling_a_pending_run_means_it_never_runs(migrated_engine: Engine) -> None:
    exp = _experiment(migrated_engine)
    run_id, _ = submit(migrated_engine, _spec(exp, "never"))
    assert request_cancel(migrated_engine, run_id) == "cancelled"

    async def execute(_run: Run, _token: CancelToken) -> None:
        raise AssertionError("a cancelled run must not execute")

    assert await Worker(migrated_engine, execute).run_once() is None


def _crash(engine: Engine, run_id: uuid.UUID, attempts: int) -> None:
    """Leave a run as a dead worker would: running, with an old heartbeat."""
    with Session(engine) as s, s.begin():
        s.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(
                status="running",
                worker_id="dead",
                attempts=attempts,
                heartbeat_at=func.now() - text("interval '1 hour'"),
            )
        )


async def test_a_run_lost_in_a_restart_is_resumed(migrated_engine: Engine) -> None:
    exp = _experiment(migrated_engine)
    run_id, _ = submit(migrated_engine, _spec(exp, "crashy"))
    _crash(migrated_engine, run_id, attempts=1)
    assert recover(migrated_engine, timedelta(minutes=5)) == {"requeued": 1, "failed": 0}

    async def execute(_run: Run, _token: CancelToken) -> None:
        return None

    assert await Worker(migrated_engine, execute).run_once() == run_id
    run = _run(migrated_engine, run_id)
    assert (run.status, run.attempts) == ("succeeded", 2)


async def test_a_run_that_keeps_dying_is_marked_failed(migrated_engine: Engine) -> None:
    exp = _experiment(migrated_engine)
    run_id, _ = submit(migrated_engine, _spec(exp, "doomed"))
    _crash(migrated_engine, run_id, attempts=3)
    assert recover(migrated_engine, timedelta(minutes=5), max_attempts=3) == {
        "requeued": 0,
        "failed": 1,
    }
    run = _run(migrated_engine, run_id)
    assert run.status == "failed" and "worker lost" in (run.error or "")


async def test_a_live_run_is_not_recovered(migrated_engine: Engine) -> None:
    exp = _experiment(migrated_engine)
    run_id, _ = submit(migrated_engine, _spec(exp, "alive"))
    claimed = asyncio.Event()
    release = asyncio.Event()

    async def execute(_run: Run, _token: CancelToken) -> None:
        claimed.set()
        await release.wait()

    task = asyncio.create_task(Worker(migrated_engine, execute).run_once())
    await claimed.wait()
    assert recover(migrated_engine, timedelta(minutes=5)) == {"requeued": 0, "failed": 0}
    release.set()
    await task
    assert _run(migrated_engine, run_id).status == "succeeded"


async def test_an_executor_error_fails_the_run_with_its_message(
    migrated_engine: Engine,
) -> None:
    exp = _experiment(migrated_engine)
    run_id, _ = submit(migrated_engine, _spec(exp, "boom"))

    async def execute(_run: Run, _token: CancelToken) -> None:
        raise RuntimeError("model gateway unreachable")

    await Worker(migrated_engine, execute).run_once()
    run = _run(migrated_engine, run_id)
    assert run.status == "failed"
    assert run.error == "RuntimeError: model gateway unreachable"
