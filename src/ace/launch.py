"""Launch an experiment as queued runs, and execute them in a worker.

``launch`` registers the experiment, creates the matched task set once (tasks and
their separately stored answers), and queues one run per arm label and seed. Each
run's ``plan`` names its label, split and task ids, so every run of the experiment
plays the same tasks and the paired analysis can match them.

``execute`` is the worker's executor for one run:

- Arms E and F first evolve their protocol under this run, so its generations show
  live; the episodes then use the promoted version (the reference codec if none was
  promoted). Arms control to D run their episodes directly.
- Each episode is recorded in its own transaction and scored by the evaluator's
  credentials as soon as it ends, then a progress event is logged.
- Pause and cancel are honoured between episodes and between generations.

Budgets apply per run: each arm gets the configured budget, so arms stay matched.
"""

import asyncio
import tempfile
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from ace.config import Arm, ExperimentConfig, parse_config
from ace.db import models as m
from ace.jobs import Cancelled, CancelToken, log_event
from ace.matched import ArmEntry, entries_for, run_matched, tasks_for

Split = Literal["train", "validation"]


def labels_for(config: ExperimentConfig) -> list[str]:
    return [e.label for e in entries_for(config)]


def launch(
    engine: Engine,
    config: ExperimentConfig,
    *,
    labels: Sequence[str] | None = None,
    limit: int | None = None,
    split: Split = "validation",
    name: str | None = None,
) -> uuid.UUID:
    """Register the experiment and queue its runs; returns the experiment id."""
    entries = {e.label: e for e in entries_for(config)}
    chosen = list(labels) if labels else list(entries)
    unknown = [lab for lab in chosen if lab not in entries]
    if unknown:
        raise ValueError(f"unknown arm labels {unknown}; configured: {list(entries)}")
    if split not in ("train", "validation"):
        raise ValueError("the final test split is opened only by the evaluator")
    tasks = tasks_for(config, split)[:limit]
    with Session(engine) as s, s.begin():
        exp = m.Experiment(
            id=uuid.uuid4(),
            name=name or config.name,
            config=config.resolved(),
            config_hash=config.config_hash(),
        )
        s.add(exp)
        s.flush()
        ids: dict[str, str] = {}
        for st in tasks:
            t = st.task
            row = m.Task(
                id=uuid.uuid4(),
                family=t.family,
                generator_version=t.generator_version,
                seed=t.seed,
                split=split,
                sender_view=t.sender_view,
                receiver_view=t.receiver_view,
            )
            s.add(row)
            s.flush()
            s.add(m.TaskAnswer(task_id=row.id, answer=t.answer))
            ids[t.id] = str(row.id)
        s.flush()
        for label in chosen:
            entry = entries[label]
            for seed in config.seeds:
                run = m.Run(
                    id=uuid.uuid4(),
                    experiment_id=exp.id,
                    arm=entry.arm.value,
                    seed=seed,
                    config_hash=entry.config.config_hash(),
                    idempotency_key=f"{exp.id}:{label}:{seed}",
                    plan={"label": label, "split": split, "limit": limit, "tasks": ids},
                )
                s.add(run)
                s.flush()
                log_event(s, run.id, "submitted", {"label": label, "tasks": len(ids)})
        return exp.id


def _sync_checkpoint(token: CancelToken) -> Any:
    """``token.check`` for code running in a worker thread (evolution)."""

    def check() -> None:
        asyncio.run(token.check())

    return check


async def execute(
    run: m.Run, token: CancelToken, *, store: Any = None, evaluator: Engine | None = None
) -> None:
    """Execute one launched run (see the module docstring)."""
    from ace.db import agent_database_url, database_url, evaluator_database_url
    from ace.evaluator.service import score_episode
    from ace.recording import Recorder
    from ace.store import DbStore

    engine = token._engine
    if run.plan is None:
        raise ValueError(f"run {run.id} has no launch plan")
    plan = run.plan
    label, split = str(plan["label"]), plan["split"]
    tasks = {k: uuid.UUID(v) for k, v in plan["tasks"].items()}
    with Session(engine) as s:
        experiment = s.get_one(m.Experiment, run.experiment_id)
        s.expunge(experiment)
    config = parse_config(experiment.config)
    store = store or DbStore(engine)
    evaluator_url = evaluator_database_url()
    owned = evaluator is None
    if evaluator is None:
        if evaluator_url is None:
            raise RuntimeError("a launched run needs ACE_EVALUATOR_DATABASE_URL to score episodes")
        from sqlalchemy import create_engine

        evaluator = create_engine(evaluator_url)
    protocols: dict[Arm, Any] = {}
    with tempfile.TemporaryDirectory() as tmp:
        if Arm(run.arm) in (Arm.E, Arm.F):
            from ace.codecs.runner import CodecRunner
            from ace.evolve import evolve_arm, protocols_from

            agent_url = agent_database_url()
            if agent_url is None or evaluator_url is None:
                raise RuntimeError(
                    "evolving arms E and F needs ACE_AGENT_DATABASE_URL and "
                    "ACE_EVALUATOR_DATABASE_URL"
                )
            report = await asyncio.to_thread(
                evolve_arm,
                config,
                "E" if Arm(run.arm) is Arm.E else "F",
                owner_url=database_url(),
                evaluator_url=evaluator_url,
                agent_url=agent_url,
                store=store,
                runner=CodecRunner(),
                out=Path(tmp),
                experiment_id=run.experiment_id,
                run_id=run.id,
                checkpoint=_sync_checkpoint(token),
                seed=run.seed,
            )
            protocols = protocols_from([report])
        entry: ArmEntry = next(
            e for e in entries_for(config, protocols=protocols or None) if e.label == label
        )
        from ace.agents import FileMemoryStore

        with Session(engine, expire_on_commit=False) as s:
            recorder = Recorder.for_launched_run(
                s,
                entry.config,
                store,
                experiment=experiment,
                run_id=run.id,
                label=label,
                seed=run.seed,
                tasks=tasks,
            )
            done = 0
            started = time.monotonic()

            async def record(e: ArmEntry, t: Any, r: Any) -> None:
                nonlocal done
                recorder.episode(r, split_task=t, config=e.config, label=e.label)
                s.commit()
                with Session(evaluator) as es, es.begin():
                    score_episode(es, uuid.UUID(r.episode_id))
                done += 1
                log_event(
                    s,
                    run.id,
                    "episode",
                    {
                        "done": done,
                        "total": len(tasks),
                        "episode_id": r.episode_id,
                        "seconds": round(time.monotonic() - started, 3),
                    },
                )
                s.commit()

            try:
                result = await run_matched(
                    [entry],
                    store=store,
                    memory=FileMemoryStore(Path(tmp) / "memory"),
                    split=split,
                    limit=plan["limit"],
                    on_episode=record,
                    experiment_id=str(run.experiment_id),
                    seeds=[run.seed],
                    checkpoint=token.check,
                )
            finally:
                if owned:
                    evaluator.dispose()
            if result.budget and result.budget.get("stop_reason"):
                log_event(s, run.id, "finished", {"budget": result.budget})
                s.commit()


def progress(s: Session, experiment_id: uuid.UUID) -> list[dict[str, Any]]:
    """One row per run: status, episodes done of planned, latest generation."""
    runs = list(
        s.scalars(
            select(m.Run)
            .where(m.Run.experiment_id == experiment_id)
            .order_by(m.Run.created_at, m.Run.idempotency_key)
        )
    )
    ids = [r.id for r in runs]
    episodes = dict(
        s.execute(
            select(m.Episode.run_id, func.count())
            .where(m.Episode.run_id.in_(ids))
            .group_by(m.Episode.run_id)
        ).all()
    )
    generations = dict(
        s.execute(
            select(m.Generation.run_id, func.max(m.Generation.number))
            .where(m.Generation.run_id.in_(ids))
            .group_by(m.Generation.run_id)
        ).all()
    )
    out = []
    for r in runs:
        planned = len(r.plan["tasks"]) if r.plan else None
        out.append(
            {
                "id": str(r.id),
                "label": r.plan["label"] if r.plan else r.arm,
                "arm": r.arm,
                "seed": r.seed,
                "status": r.status,
                "pause_requested": r.pause_requested,
                "cancel_requested": r.cancel_requested,
                "episodes": episodes.get(r.id, 0),
                "planned": planned,
                "generation": generations.get(r.id),
                "error": r.error,
            }
        )
    return out


__all__ = ["Cancelled", "execute", "labels_for", "launch", "progress"]
