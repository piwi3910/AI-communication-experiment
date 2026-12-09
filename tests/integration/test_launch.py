"""Launching an experiment as queued runs, executed by a worker, with live
progress, pause, resume and cancel (mock models, throwaway schema)."""

import asyncio
import functools
import json
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, func, select, text
from sqlalchemy.orm import Session

from ace import api, jobs, web
from ace.config import load_config
from ace.db import models as m
from ace.launch import execute, launch, progress

from .conftest import URL

pytestmark = pytest.mark.integration
CONFIG = Path(__file__).parent.parent.parent / "examples" / "mock-baselines.yaml"
H = {"Authorization": "Bearer adm"}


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


def _worker(engine: Engine, evaluator: Engine) -> jobs.Worker:
    return jobs.Worker(engine, functools.partial(execute, evaluator=evaluator), heartbeat_seconds=1)


def _events(engine: Engine, run_id: uuid.UUID) -> list[str]:
    with Session(engine) as s:
        return list(
            s.scalars(
                select(m.RunEvent.kind).where(m.RunEvent.run_id == run_id).order_by(m.RunEvent.id)
            )
        )


def _status(engine: Engine, run_id: uuid.UUID) -> str:
    with Session(engine) as s:
        return str(s.scalar(select(m.Run.status).where(m.Run.id == run_id)))


async def test_launched_runs_share_tasks_and_are_executed_scored_and_paired(
    migrated_engine: Engine, evaluator: Engine
) -> None:
    from ace import analysis

    config = load_config(CONFIG)
    eid = launch(migrated_engine, config, labels=["control", "A", "B"], limit=2)
    worker = _worker(migrated_engine, evaluator)
    while await worker.run_once() is not None:
        pass
    with Session(migrated_engine) as s:
        rows = progress(s, eid)
        assert len(rows) == 3 * len(config.seeds)
        assert all(r["status"] == "succeeded" for r in rows), rows
        assert all(r["episodes"] == r["planned"] == 2 for r in rows)
        assert s.scalar(select(func.count()).select_from(m.Task)) == 2  # one matched set
        assert s.scalar(select(func.count()).select_from(m.Score)) == 3 * 2 * len(config.seeds)
        episodes = analysis.episode_rows(s, eid)
    summary = {a.label: a for a in analysis.summarize(episodes)}
    assert summary["B"].vs_reference is not None
    assert summary["B"].vs_reference["pairs"] == 2 * len(config.seeds)
    run_id = uuid.UUID(rows[0]["id"])
    assert _events(migrated_engine, run_id) == ["submitted", "episode", "episode", "finished"]


async def test_pause_holds_a_run_until_resumed_and_both_are_recorded(
    migrated_engine: Engine, evaluator: Engine
) -> None:
    eid = launch(migrated_engine, load_config(CONFIG), labels=["A"], limit=2)
    with Session(migrated_engine) as s:
        run_id = s.scalars(select(m.Run.id).where(m.Run.experiment_id == eid)).first()
    assert run_id is not None
    jobs.request_pause(migrated_engine, run_id)
    task = asyncio.create_task(_worker(migrated_engine, evaluator).run_once())
    for _ in range(100):
        if _status(migrated_engine, run_id) == "paused":
            break
        await asyncio.sleep(0.1)
    assert _status(migrated_engine, run_id) == "paused"
    with Session(migrated_engine) as s:
        assert s.scalar(select(func.count()).select_from(m.Episode)) == 0  # held before work
    jobs.request_resume(migrated_engine, run_id)
    assert await task == run_id
    assert _status(migrated_engine, run_id) == "succeeded"
    kinds = _events(migrated_engine, run_id)
    assert kinds[:4] == ["submitted", "pause_requested", "paused", "resume_requested"]
    assert "resumed" in kinds and kinds[-1] == "finished"


async def test_cancel_stops_a_paused_run_and_is_recorded(
    migrated_engine: Engine, evaluator: Engine
) -> None:
    eid = launch(migrated_engine, load_config(CONFIG), labels=["A"], limit=2)
    with Session(migrated_engine) as s:
        run_id = s.scalars(select(m.Run.id).where(m.Run.experiment_id == eid)).first()
    assert run_id is not None
    jobs.request_pause(migrated_engine, run_id)
    task = asyncio.create_task(_worker(migrated_engine, evaluator).run_once())
    for _ in range(100):
        if _status(migrated_engine, run_id) == "paused":
            break
        await asyncio.sleep(0.1)
    jobs.request_cancel(migrated_engine, run_id)
    await task
    assert _status(migrated_engine, run_id) == "cancelled"
    kinds = _events(migrated_engine, run_id)
    assert "cancel_requested" in kinds and "cancelled" in kinds


def test_a_client_receives_progress_events_while_a_run_executes(
    migrated_engine: Engine, evaluator: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACE_ADMIN_TOKEN", "adm")
    monkeypatch.setattr(api, "owner_engine", lambda: migrated_engine)
    client = TestClient(web.app)
    config = load_config(CONFIG)
    r = client.post(
        "/api/experiments/launch",
        headers=H,
        json={"config": config.resolved(), "labels": ["A"], "limit": 2},
    )
    assert r.status_code == 201, r.text
    eid = r.json()["id"]
    runs = client.get(f"/api/experiments/{eid}/progress", headers=H).json()
    for run in runs:  # hold every run until the stream is open
        assert client.post(f"/api/runs/{run['id']}/pause", headers=H).status_code == 200

    def work() -> None:
        worker = _worker(migrated_engine, evaluator)
        while asyncio.run(worker.run_once()) is not None:
            pass

    def resume_later() -> None:
        time.sleep(1.5)
        for run in runs:
            client.post(f"/api/runs/{run['id']}/resume", headers=H)

    threads = [threading.Thread(target=work), threading.Thread(target=resume_later)]
    for t in threads:
        t.start()
    snapshots = []
    with client.stream(
        "GET", f"/api/experiments/{eid}/events", params={"interval": 0.2}, headers=H
    ) as stream:
        event = None
        for line in stream.iter_lines():
            if line.startswith("event: "):
                event = line.removeprefix("event: ")
            elif line.startswith("data: ") and event == "progress":
                snapshots.append(json.loads(line.removeprefix("data: ")))
    for t in threads:
        t.join(timeout=60)
    statuses = [[r["status"] for r in snap] for snap in snapshots]
    assert any("paused" in s or "running" in s for s in statuses), statuses
    assert all(s == "succeeded" for s in statuses[-1])
    assert snapshots[-1][0]["episodes"] == 2
    events = client.get(f"/api/runs/{runs[0]['id']}/events", headers=H).json()
    assert [e["kind"] for e in events][-1] == "finished"


async def test_a_requeued_run_resumes_without_recording_tasks_twice(
    migrated_engine: Engine, evaluator: Engine
) -> None:
    from sqlalchemy import update

    eid = launch(migrated_engine, load_config(CONFIG), labels=["A"], limit=3)
    worker = _worker(migrated_engine, evaluator)
    while await worker.run_once() is not None:
        pass
    with Session(migrated_engine) as s, s.begin():  # as if its worker had died
        run_id = s.scalars(select(m.Run.id).where(m.Run.experiment_id == eid)).first()
        assert run_id is not None
        s.execute(update(m.Run).where(m.Run.id == run_id).values(status="pending"))
    assert await worker.run_once() == run_id
    with Session(migrated_engine) as s:
        n = s.scalar(select(func.count()).select_from(m.Episode).where(m.Episode.run_id == run_id))
        assert n == 3  # nothing recorded twice
        detail = s.scalars(
            select(m.RunEvent.detail).where(
                m.RunEvent.run_id == run_id, m.RunEvent.kind == "resumed"
            )
        ).one()
        assert detail["episodes_kept"] == 3
    assert _status(migrated_engine, run_id) == "succeeded"


async def test_an_operator_retries_a_failed_run_and_it_resumes(
    migrated_engine: Engine, evaluator: Engine
) -> None:
    from sqlalchemy import update

    eid = launch(migrated_engine, load_config(CONFIG), labels=["A"], limit=3)
    worker = _worker(migrated_engine, evaluator)
    while await worker.run_once() is not None:
        pass
    with Session(migrated_engine) as s, s.begin():  # as if the database had refused it
        run_id = s.scalars(select(m.Run.id).where(m.Run.experiment_id == eid)).first()
        assert run_id is not None
        s.execute(update(m.Run).where(m.Run.id == run_id).values(status="failed", error="no slots"))
    with Session(migrated_engine) as s:
        other = list(
            s.scalars(select(m.Run.id).where(m.Run.experiment_id == eid, m.Run.id != run_id))
        )
    assert jobs.request_retry(migrated_engine, run_id) == "pending"
    for r in other:
        assert jobs.request_retry(migrated_engine, r) == "succeeded"  # only failed runs
    assert await worker.run_once() == run_id
    assert _status(migrated_engine, run_id) == "succeeded"
    with Session(migrated_engine) as s:
        n = s.scalar(select(func.count()).select_from(m.Episode).where(m.Episode.run_id == run_id))
        assert n == 3
        retried = s.scalars(
            select(m.RunEvent.detail).where(
                m.RunEvent.run_id == run_id, m.RunEvent.kind == "submitted"
            )
        ).all()
        assert {"retry": True, "previous_error": "no slots"} in retried


async def test_a_resumed_run_scores_what_the_interruption_left_unscored(
    migrated_engine: Engine, evaluator: Engine
) -> None:
    from sqlalchemy import delete, update

    eid = launch(migrated_engine, load_config(CONFIG), labels=["A"], limit=3)
    worker = _worker(migrated_engine, evaluator)
    while await worker.run_once() is not None:
        pass
    with Session(migrated_engine) as s, s.begin():  # died between recording and scoring
        run_id = s.scalars(select(m.Run.id).where(m.Run.experiment_id == eid)).first()
        assert run_id is not None
        last = s.scalars(
            select(m.Episode.id).where(m.Episode.run_id == run_id).order_by(m.Episode.started_at)
        ).all()[-1]
        s.execute(delete(m.Score).where(m.Score.episode_id == last))
        s.execute(update(m.Run).where(m.Run.id == run_id).values(status="pending"))
    assert await worker.run_once() == run_id
    with Session(migrated_engine) as s:
        scored = s.scalar(
            select(func.count())
            .select_from(m.Score)
            .join(m.Episode, m.Episode.id == m.Score.episode_id)
            .where(m.Episode.run_id == run_id)
        )
        assert scored == 3
        details = s.scalars(
            select(m.RunEvent.detail).where(
                m.RunEvent.run_id == run_id, m.RunEvent.kind == "resumed"
            )
        ).all()
        assert {"scored_late": 1} in details
