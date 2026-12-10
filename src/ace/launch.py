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
import dataclasses
import json
import tempfile
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from ace.config import Arm, ExperimentConfig, ModelEndpoint, parse_config
from ace.db import models as m
from ace.jobs import Cancelled, CancelToken, log_event
from ace.matched import ArmEntry, entries_for, run_matched, tasks_for
from ace.probes import Probe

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
    if evaluator is None:
        if evaluator_url is None:
            raise RuntimeError("a launched run needs ACE_EVALUATOR_DATABASE_URL to score episodes")
        from ace.db import shared_engine

        evaluator = shared_engine(evaluator_url)
    _score_unscored(engine, evaluator, run.id)
    if plan.get("variant") == "observer":
        await _observe(run, token, plan, config, experiment, store, evaluator)
        return
    protocols: dict[Arm, Any] = {}
    probe = Probe(plan["probe"]["kind"], plan["probe"]["rate"]) if plan.get("probe") else None
    mismatch = None
    variant = plan.get("variant")
    split_tasks = None
    if variant is not None:
        base_run = uuid.UUID(plan["base_run"])
        if Arm(run.arm) in (Arm.E, Arm.F, Arm.G):
            with Session(engine) as s:
                active, older = _evolved(s, store, run.experiment_id, run.arm, run.seed)
                if variant == "transfer":  # new agents get the package; it is setup
                    package = onboarding_bytes(s, run.experiment_id, active)
                    active = dataclasses.replace(active, setup_bytes=active.setup_bytes + package)
            protocols = {Arm(run.arm): active}
            mismatch = older
        if variant == "transfer":
            data = config.resolved()
            data["models"] = {**data["models"], **plan.get("models", {})}
            data["roles"] = {
                **data["roles"],
                "sender": plan["pair"][0],
                "receiver": plan["pair"][1],
            }
            config = parse_config(data)
        if split == "test":
            from ace.evaluator.final_test import open_final_test
            from ace.tasks.splits import build_splits, plan_for

            with Session(engine) as s:  # refuses unless the base run is frozen
                split_tasks = open_final_test(s, build_splits(plan_for(config.task)), base_run)
    # Resume: a run whose worker died is requeued; it skips the tasks it recorded.
    with Session(engine) as s:
        recorded = set(s.scalars(select(m.Episode.task_id).where(m.Episode.run_id == run.id)))
        evolved_name = (
            f"G/p1/seed-{run.seed}"
            if Arm(run.arm) is Arm.G
            else f"{run.arm}/seed-{run.seed}/evolution"
        )
        competed = Arm(run.arm) is Arm.G and any(
            "competition" in (d or {})
            for d in s.scalars(
                select(m.RunEvent.detail).where(
                    m.RunEvent.run_id == run.id, m.RunEvent.kind == "generation"
                )
            )
        )
        evolved_before = (
            variant is None
            and (Arm(run.arm) in (Arm.E, Arm.F) or competed)
            and s.scalar(
                select(m.Population.id).where(
                    m.Population.experiment_id == run.experiment_id,
                    m.Population.name == evolved_name,
                )
            )
            is not None
        )
        if recorded or evolved_before:
            log_event(
                s,
                run.id,
                "resumed",
                {
                    "attempt": run.attempts,
                    "episodes_kept": len(recorded),
                    "evolved": evolved_before,
                },
            )
            s.commit()
    if split_tasks is None:
        split_tasks = tasks_for(config, split)
    split_tasks = [
        st for st in split_tasks[: plan["limit"]] if tasks.get(st.task.id) not in recorded
    ]
    with tempfile.TemporaryDirectory() as tmp:
        if evolved_before:  # evolution is not repeated: keep what it promoted
            with Session(engine) as s:
                active, _ = _evolved(s, store, run.experiment_id, run.arm, run.seed)
            protocols = {Arm(run.arm): active}
        elif variant is None and Arm(run.arm) is Arm.G:
            from ace.codecs.runner import CodecRunner
            from ace.competition import compete

            agent_url = agent_database_url()
            if agent_url is None or evaluator_url is None:
                raise RuntimeError(
                    "arm G needs ACE_AGENT_DATABASE_URL and ACE_EVALUATOR_DATABASE_URL"
                )
            outcome = await asyncio.to_thread(
                compete,
                config,
                seed=run.seed,
                experiment_id=run.experiment_id,
                run_id=run.id,
                owner_url=database_url(),
                evaluator_url=evaluator_url,
                agent_url=agent_url,
                store=store,
                runner=CodecRunner(),
                out=Path(tmp),
                checkpoint=_sync_checkpoint(token),
            )
            protocols = {
                Arm.G: dataclasses.replace(
                    outcome["protocol"], setup_bytes=outcome["migration_bytes"]
                )
            }
            with Session(engine) as s:
                log_event(
                    s,
                    run.id,
                    "generation",
                    {"competition": {k: v for k, v in outcome.items() if k != "protocol"}},
                )
                s.commit()
        elif variant is None and Arm(run.arm) in (Arm.E, Arm.F):
            from ace.codecs.runner import CodecRunner
            from ace.evolve import evolve_arm

            agent_url = agent_database_url()
            if agent_url is None or evaluator_url is None:
                raise RuntimeError(
                    "evolving arms E and F needs ACE_AGENT_DATABASE_URL and "
                    "ACE_EVALUATOR_DATABASE_URL"
                )
            await asyncio.to_thread(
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
            with Session(engine) as s:  # as the registry holds it (dictionary included)
                active, _ = _evolved(s, store, run.experiment_id, run.arm, run.seed)
            protocols = {Arm(run.arm): active}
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
                population=f"{label}@{variant}/seed-{run.seed}" if variant else None,
            )
            s.commit()  # never hold a transaction open across model calls (idle timeout)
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
                        "done": done + len(recorded),
                        "total": len(tasks),
                        "episode_id": r.episode_id,
                        "seconds": round(time.monotonic() - started, 3),
                    },
                )
                s.commit()

            result = await run_matched(
                [entry],
                store=store,
                memory=FileMemoryStore(Path(tmp) / "memory"),
                split=split,
                on_episode=record,
                experiment_id=str(run.experiment_id),
                seeds=[run.seed],
                checkpoint=token.check,
                tasks=split_tasks,
                probe=probe,
                mismatch=mismatch,
            )
            if result.budget and result.budget.get("stop_reason"):
                log_event(s, run.id, "finished", {"budget": result.budget})
                s.commit()


async def _observe(
    run: m.Run,
    token: CancelToken,
    plan: dict[str, Any],
    config: ExperimentConfig,
    experiment: m.Experiment,
    store: Any,
    evaluator: Engine,
) -> None:
    """The observer variant (``ace.observer``): the base run's first ``examples``
    messages (in task order) are examples; every later message is a test."""
    from ace.agents import Agent, Budget, FileMemoryStore, Tool
    from ace.agents.runtime import ToolOutcome
    from ace.episode import CHOOSE, SUBMIT_RECORD, EpisodeResult, configured_adapter
    from ace.evaluator.scoring import score_record, score_referential
    from ace.evaluator.service import score_episode
    from ace.observer import PROMPT, Example, meaning, observable, observer_input
    from ace.recording import Recorder

    engine = token._engine
    base_run = uuid.UUID(plan["base_run"])
    label, seed = str(plan["label"]), run.seed
    tasks = {k: uuid.UUID(v) for k, v in plan["tasks"].items()}
    by_row = {v: k for k, v in tasks.items()}
    generated = {st.task.id: st for st in tasks_for(config, plan["split"])[: plan["limit"]]}
    with Session(engine) as s:
        sent = s.execute(
            select(m.Episode.task_id, m.Message.payload_artifact_hash, m.Message.codec)
            .join(m.Message, m.Message.episode_id == m.Episode.id)
            .where(m.Episode.run_id == base_run, m.Message.seq == 0)
        ).all()
        recorded = set(s.scalars(select(m.Episode.task_id).where(m.Episode.run_id == run.id)))
    messages = {
        by_row[task_id]: observable(store.get(digest), codec)
        for task_id, digest, codec in sent
        if task_id in by_row
    }
    order = [gid for gid in generated if gid in messages]  # the split's task order
    k = int(plan["examples"])
    family = config.task.family
    examples = [
        Example(messages[g], meaning(family, generated[g].task.sender_view)) for g in order[:k]
    ]
    tests = [g for g in order[k:] if tasks[g] not in recorded]
    act_spec = CHOOSE if family == "referential" else SUBMIT_RECORD
    endpoint_model = config.models[config.roles.receiver].model
    budget = Budget(
        tokens=config.budgets.tokens // 2, seconds=config.budgets.wall_clock_seconds / 2
    )
    with tempfile.TemporaryDirectory() as tmp, Session(engine, expire_on_commit=False) as s:
        memory = FileMemoryStore(Path(tmp))
        recorder = Recorder.for_launched_run(
            s,
            config,
            store,
            experiment=experiment,
            run_id=run.id,
            label=label,
            seed=seed,
            tasks=tasks,
            population=f"{label}@observer/seed-{seed}",
        )
        s.commit()  # never hold a transaction open across model calls (idle timeout)
        started = time.monotonic()
        for i, gid in enumerate(tests, 1):
            await token.check()
            st = generated[gid]
            task = st.task
            action: dict[str, Any] = {}

            async def act(args: dict[str, Any], action: dict[str, Any] = action) -> ToolOutcome:
                if family == "referential":
                    action["id"] = str(args.get("id", ""))
                else:
                    rec = args.get("record")
                    action["record"] = rec if isinstance(rec, dict) else None
                return ToolOutcome(json.dumps({"recorded": True}), end_turn=True)

            adapter = configured_adapter(config, "receiver", seed)
            observer = Agent(
                name="receiver",
                system_prompt=PROMPT[family],
                adapter=adapter,
                tools=[Tool(act_spec, act)],
                memory=memory.for_agent(f"observer-{run.id}-{i}", "receiver"),
                budget=budget,
                seed=seed,
            )
            t0 = time.monotonic()
            try:
                result = await observer.run(
                    observer_input(examples, messages[gid], task.receiver_view)
                )
            finally:
                close = getattr(adapter, "aclose", None)
                if close is not None:
                    await close()
            score = (
                score_referential(task.answer, action.get("id"))
                if family == "referential"
                else score_record(task.answer, action.get("record"))
            )
            trace = {
                "episode_id": None,
                "observer": True,
                "base_run": str(base_run),
                "examples": [e.message for e in examples],
                "message": messages[gid],
                "receiver_view": task.receiver_view,
                "context": [dataclasses.asdict(c) for c in observer.context],
                "action": action,
            }
            episode_id = str(uuid.uuid4())
            trace["episode_id"] = episode_id
            r = EpisodeResult(
                episode_id=episode_id,
                run_id=str(run.id),
                arm=Arm(run.arm),
                seed=seed,
                config_hash=config.config_hash(),
                task=task,
                action=action,
                score=score,
                messages=[],
                rejected=[],
                sender=None,
                receiver=result,
                seconds=time.monotonic() - t0,
                trace_hash=store.put(json.dumps(trace, default=str, sort_keys=True).encode()),
                agent_models={"receiver": endpoint_model},
            )
            recorder.episode(r, split_task=st, config=config, label=label)
            s.commit()
            with Session(evaluator) as es, es.begin():
                score_episode(es, uuid.UUID(episode_id))
            log_event(
                s,
                run.id,
                "episode",
                {
                    "done": i + len(recorded),
                    "total": len(order) - k,
                    "episode_id": episode_id,
                    "seconds": round(time.monotonic() - started, 3),
                },
            )
            s.commit()


def _score_unscored(engine: Engine, evaluator: Engine, run_id: uuid.UUID) -> None:
    """A resumed run: score the episodes it recorded but whose scoring was cut off
    by the interruption (they are skipped as recorded, so nothing else would)."""
    from sqlalchemy import exists

    from ace.evaluator.service import score_episode

    with Session(engine) as s:
        unscored = list(
            s.scalars(
                select(m.Episode.id).where(
                    m.Episode.run_id == run_id,
                    ~exists(select(m.Score.episode_id).where(m.Score.episode_id == m.Episode.id)),
                )
            )
        )
    if not unscored:
        return
    for episode_id in unscored:
        with Session(evaluator) as es, es.begin():
            score_episode(es, episode_id)
    with Session(engine) as s:
        log_event(s, run_id, "resumed", {"scored_late": len(unscored)})
        s.commit()


def _evolved(
    s: Session, store: Any, experiment_id: uuid.UUID, arm: str, seed: int
) -> tuple[Any, Any]:
    """The protocol arm E or F evolved for this seed in this experiment (the
    reference codec if nothing was promoted), and the version before it (its parent,
    or the reference codec): what a lagging receiver would run."""
    from ace.codecs.session import Protocol
    from ace.evolve import REFERENCE
    from ace.registry import Registry, version_hash

    reference = Protocol(version_hash(REFERENCE, {}, None), REFERENCE)
    if Arm(arm) is Arm.G:
        return _competition_winner(s, store, experiment_id, seed, reference)
    population = s.scalar(
        select(m.Population.id).where(
            m.Population.experiment_id == experiment_id,
            m.Population.name == f"{arm}/seed-{seed}/evolution",
        )
    )
    if population is None:
        return reference, reference
    reg = Registry(s, store)
    active = reg.active(population)
    if active is None:
        return reference, reference
    v = s.get_one(m.ProtocolVersion, active)
    current = protocol_of(s, store, active)
    if v.parent_id is None:
        return current, reference
    return current, protocol_of(s, store, v.parent_id)


def protocol_of(s: Session, store: Any, version_id: uuid.UUID, setup_bytes: int = 0) -> Any:
    """A registered version as a launched run plays it: source and dictionary (the
    dictionary's bytes are charged on the first message). The payload schema is
    left out of the sender's prompt, as it was for the first launched runs; it is
    counted in the onboarding package (``onboarding_bytes``)."""
    from ace.codecs.session import Protocol
    from ace.registry import Registry

    v = s.get_one(m.ProtocolVersion, version_id)
    dictionary = store.get(v.dictionary_artifact_hash) if v.dictionary_artifact_hash else b""
    return Protocol(
        v.version_hash,
        Registry(s, store).source(version_id),
        dictionary=dictionary,
        setup_bytes=setup_bytes,
    )


def _competition_winner(
    s: Session, store: Any, experiment_id: uuid.UUID, seed: int, reference: Any
) -> tuple[Any, Any]:
    """Arm G after an interruption or for a variant: the best active protocol across
    the seed's populations (as ``ace.competition`` ranks them), with the migrated
    bytes already spent as its setup cost; the previous version is the reference."""
    from ace.competition import _score
    from ace.registry import Registry

    pops = list(
        s.scalars(
            select(m.Population.id).where(
                m.Population.experiment_id == experiment_id,
                m.Population.name.like(f"G/p%/seed-{seed}"),
            )
        )
    )
    reg = Registry(s, store)
    actives = [a for a in (reg.active(p) for p in pops) if a is not None]
    if not actives:
        return reference, reference
    best = max(actives, key=lambda a: _score(s, a))
    migrated = s.execute(
        select(m.ProtocolEvent.protocol_version_id, m.ProtocolEvent.details)
        .join(m.ProtocolVersion, m.ProtocolVersion.id == m.ProtocolEvent.protocol_version_id)
        .where(m.ProtocolVersion.population_id.in_(pops), m.ProtocolEvent.kind == "migrated")
    ).all()
    # once per migrated version (runs settled before #61 could record one twice)
    per_version = {version: int(details["bytes"]) for version, details in migrated}
    protocol = protocol_of(s, store, best, setup_bytes=sum(per_version.values()))
    return protocol, reference


def launch_variants(
    engine: Engine,
    experiment_id: uuid.UUID,
    *,
    labels: Sequence[str] | None = None,
    probes: Sequence[Probe] = (),
    final_test: bool = False,
    limit: int | None = None,
    observer_examples: int | None = None,
    transfer: Sequence[tuple[str, str]] = (),
    models: dict[str, Any] | None = None,
) -> list[uuid.UUID]:
    """Queue variants of an experiment's finished runs, one per base run:

    - a **probe** (``ace.probes``) replays the base run's arm on the same validation
      tasks with the channel or receiver altered, so each probed episode pairs with
      its clean twin;
    - the **final test** freezes the base run (its protocol can no longer change)
      and plays the sealed test split once, which the evaluator opens only for a
      frozen run. For referential tasks it holds held-out attribute combinations.

    - the **observer** (``ace.observer``) reads the base run's messages: the first
      ``observer_examples`` (with what their sender described) teach it, and it
      decodes the rest;
    - a **transfer** (one per ``(sender model, receiver model)`` pair) hands the base
      run's protocol to new agents, fresh population and memory, on those models,
      replaying the base run's tasks. For arms E, F and G the agents are given the
      protocol package (source, schema, dictionary): its bytes are onboarding cost,
      charged as setup on the first message. Other arms transfer nothing but their
      shared convention (English, the fixed format, D's shorthand is lost). ``models``
      adds endpoints the experiment did not configure (config ``models`` entries).

    ``limit`` caps the final test's tasks, and replaying variants (probes, observer,
    transfer) play only the first ``limit`` of the base run's tasks.

    Arms E, F and G reuse the protocol their base run evolved; nothing evolves here."""
    from ace.evaluator.final_test import freeze_run, open_final_test
    from ace.tasks.splits import build_splits, plan_for

    created: list[uuid.UUID] = []
    with Session(engine) as s, s.begin():
        exp = s.get(m.Experiment, experiment_id)
        if exp is None:
            raise ValueError(f"no experiment {experiment_id}")
        config = parse_config(exp.config)
        bases = [
            r
            for r in s.scalars(select(m.Run).where(m.Run.experiment_id == experiment_id))
            if r.plan and not r.plan.get("variant") and r.status == "succeeded"
        ]
        if labels:
            bases = [r for r in bases if r.plan and r.plan["label"] in labels]
        if not bases:
            raise ValueError("no finished base runs to vary")
        test_ids: dict[str, str] = {}
        held_out: list[str] = []
        if final_test:
            for r in bases:
                freeze_run(s, r.id)
            s.flush()
            for st in open_final_test(s, build_splits(plan_for(config.task)), bases[0].id)[:limit]:
                t = st.task
                row = m.Task(
                    id=uuid.uuid4(),
                    family=t.family,
                    generator_version=t.generator_version,
                    seed=t.seed,
                    split="test",
                    sender_view=t.sender_view,
                    receiver_view=t.receiver_view,
                )
                s.add(row)
                s.flush()
                s.add(m.TaskAnswer(task_id=row.id, answer=t.answer))
                test_ids[t.id] = str(row.id)
                if st.held_out:
                    held_out.append(str(row.id))
        wanted: list[tuple[str, Probe | None]] = [(p.name, p) for p in probes]
        if final_test:
            wanted.append(("test", None))
        if observer_examples is not None:
            if observer_examples < 1:
                raise ValueError("the observer needs at least one example")
            wanted.append(("observer", None))
        known = set(config.models) | set(models or {})
        for model in models or {}:
            ModelEndpoint.model_validate(models[model])  # type: ignore[index]
        for sender, receiver in transfer:
            for name in (sender, receiver):
                if name not in known:
                    raise ValueError(f"unknown model {name!r}: configure it or pass it in models")
            if ">" in sender or ">" in receiver:
                raise ValueError("model names cannot contain '>'")
            wanted.append((f"transfer:{sender}>{receiver}", None))
        for r in bases:
            assert r.plan is not None
            for name, probe in wanted:
                if probe is not None and not probe.applies_to(Arm(r.arm)):
                    continue
                if Arm(r.arm) is Arm.CONTROL and (
                    name == "observer" or name.startswith("transfer:")
                ):
                    continue  # nothing communicated: nothing to observe or transfer
                label = r.plan["label"]
                test = name == "test"
                run = m.Run(
                    id=uuid.uuid4(),
                    experiment_id=experiment_id,
                    arm=r.arm,
                    seed=r.seed,
                    config_hash=r.config_hash,
                    idempotency_key=f"{experiment_id}:{label}@{name}:{r.seed}",
                    plan={
                        "label": label,
                        "variant": name,
                        "base_run": str(r.id),
                        "split": "test" if test else r.plan["split"],
                        "limit": limit if test else _first(limit, r.plan["limit"]),
                        "tasks": test_ids if test else r.plan["tasks"],
                        "held_out": held_out if test else [],
                        "probe": probe.as_dict() if probe else None,
                        "examples": observer_examples if name == "observer" else None,
                        **(_transfer_plan(name, models) if name.startswith("transfer:") else {}),
                    },
                )
                s.add(run)
                s.flush()
                log_event(s, run.id, "submitted", {"label": label, "variant": name})
                created.append(run.id)
    return created


def _first(limit: int | None, base: int | None) -> int | None:
    """A replaying variant plays the first ``limit`` of its base run's tasks (all of
    them without a limit), so every episode still pairs with the base run's."""
    if limit is None:
        return base
    return limit if base is None else min(limit, base)


def _transfer_plan(name: str, models: dict[str, Any] | None) -> dict[str, Any]:
    sender, receiver = name.removeprefix("transfer:").split(">", 1)
    extra = {k: v for k, v in (models or {}).items() if k in (sender, receiver)}
    return {"variant": "transfer", "pair": [sender, receiver], "models": extra}


def onboarding_bytes(s: Session, experiment_id: uuid.UUID, protocol: Any) -> int:
    """What new agents are handed to use an evolved protocol: its source, its
    payload schema (canonical JSON, from the registry) and its dictionary."""
    schema = s.scalar(
        select(m.ProtocolVersion.schema)
        .join(m.Population, m.Population.id == m.ProtocolVersion.population_id)
        .where(
            m.Population.experiment_id == experiment_id,
            m.ProtocolVersion.version_hash == protocol.version_hash,
        )
        .limit(1)
    )
    text = json.dumps(schema or {}, sort_keys=True, separators=(",", ":"))
    return len(protocol.source.encode()) + len(text.encode()) + len(protocol.dictionary)


def _planned(plan: dict[str, Any]) -> int:
    """How many episodes a run will record: its tasks, capped by its limit; an
    observer's first ``examples`` messages teach it and are not tested."""
    n = len(plan["tasks"])
    if plan.get("limit") is not None:
        n = min(n, int(plan["limit"]))
    if plan.get("variant") == "observer":
        n = max(0, n - int(plan.get("examples") or 0))
    return n


def run_label(r: m.Run) -> str:
    """The arm label, with the variant after ``@`` for a variant run."""
    if not r.plan:
        return r.arm
    variant = r.plan.get("variant")
    return str(r.plan["label"]) + (f"@{variant}" if variant else "")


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
        planned = _planned(r.plan) if r.plan else None
        out.append(
            {
                "id": str(r.id),
                "label": run_label(r),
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


__all__ = [
    "Cancelled",
    "execute",
    "labels_for",
    "launch",
    "launch_variants",
    "progress",
    "run_label",
]
