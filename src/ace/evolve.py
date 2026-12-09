"""``ace evolve``: evolve arm E and F protocols with LLM agents, then (optionally)
compare every configured arm on the shared matched tasks.

For each evolving arm, on its own population: the proposer and peer (LLM agents,
``ace.agents.evolvers``) act through the agent tools on the agent database role;
the evaluator scores and promotes on its own role; trials run each codec on the
training and validation tasks' payloads in the sandbox. The loop is bounded by
the config's ``evolution`` settings and budget. The protocol active at the end
is the arm's protocol for the matched comparison, which runs on the validation
split, identical for every arm.
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ace.agents.evolvers import LLMPeer, LLMProposer, Review
from ace.agents.memory import FileMemoryStore
from ace.codecs import reference_codec
from ace.codecs.runner import CodecRunner
from ace.codecs.session import Protocol
from ace.config import Arm, ExperimentConfig
from ace.db import models as m
from ace.episode import PAYLOAD_KEY
from ace.evolution import CodecTrials, Participant, run_evolution
from ace.mcp.tools import AgentContext, AgentTools
from ace.models import build_adapter
from ace.registry import Registry
from ace.store import ArtifactStore
from ace.tasks.splits import build_splits, plan_for

REFERENCE = Path(reference_codec.__file__).read_text()


def _payload(family: str, sender_view: dict[str, Any]) -> dict[str, Any]:
    key = PAYLOAD_KEY[family]
    return {key: sender_view[key]}


def evolve_arm(
    config: ExperimentConfig,
    arm: Literal["E", "F"],
    *,
    owner_url: str,
    evaluator_url: str,
    agent_url: str,
    store: ArtifactStore,
    runner: CodecRunner,
    out: Path,
    experiment_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    checkpoint: Callable[[], None] | None = None,
    seed: int | None = None,
    population_name: str | None = None,
) -> dict[str, Any]:
    """Evolve one arm's protocol. Creates its own experiment and run unless given
    those of a launched run (``ace.launch``), whose generations then show live."""
    owner = sessionmaker(create_engine(owner_url))
    evaluator = sessionmaker(create_engine(evaluator_url))
    agent_sessions = sessionmaker(create_engine(agent_url))
    splits = build_splits(plan_for(config.task))
    seed = config.seeds[0] if seed is None else seed
    ids: dict[str, list[uuid.UUID]] = {"train": [], "validation": []}
    with owner() as s, s.begin():
        if experiment_id is None:
            exp = m.Experiment(
                id=uuid.uuid4(),
                name=f"{config.name}/evolve-{arm}",
                config=config.resolved(),
                config_hash=config.config_hash(),
            )
            s.add(exp)
            s.flush()
        else:
            exp = s.get_one(m.Experiment, experiment_id)
        population = m.Population(
            id=uuid.uuid4(),
            experiment_id=exp.id,
            name=population_name
            or (f"{arm}/seed-{seed}" + ("/evolution" if experiment_id else "")),
        )
        s.add(population)
        s.flush()
        proposer_id, peer_id = uuid.uuid4(), uuid.uuid4()
        s.add(
            m.Agent(
                id=proposer_id,
                population_id=population.id,
                role="sender",
                model=config.models[config.roles.sender].model,
            )
        )
        s.add(
            m.Agent(
                id=peer_id,
                population_id=population.id,
                role="receiver",
                model=config.models[config.roles.receiver].model,
            )
        )
        if run_id is None:
            run = m.Run(
                id=uuid.uuid4(),
                experiment_id=exp.id,
                arm=arm,
                seed=seed,
                config_hash=config.config_hash(),
                idempotency_key=uuid.uuid4().hex,
            )
            s.add(run)
            s.flush()
        else:
            run = s.get_one(m.Run, run_id)
        for split, items in (("train", splits.train), ("validation", splits.validation)):
            for st in items:
                t = st.task
                tid = uuid.uuid4()
                s.add(
                    m.Task(
                        id=tid,
                        family=t.family,
                        generator_version=t.generator_version,
                        seed=t.seed,
                        split=split,
                        sender_view=t.sender_view,
                        receiver_view=t.receiver_view,
                    )
                )
                s.flush()
                s.add(m.TaskAnswer(task_id=tid, answer=t.answer))
                ids[split].append(tid)
        experiment_id, population_id, run_id = exp.id, population.id, run.id
    family = config.task.family
    samples = [_payload(family, st.task.sender_view) for st in splits.train[:8]]
    schema = {"family": family, "payload": "record" if family == "record" else "target"}
    memory = FileMemoryStore(out / "memory")
    # One memory scope per population: competing populations never share memory.
    scope = "evolve-" + "".join(
        c if c.isalnum() or c in "._-" else "-" for c in population_name or arm
    )
    review = Review()
    proposer = LLMProposer(
        build_adapter(config.models[config.roles.sender], seed=seed),
        memory.for_agent(scope, "proposer"),
        arm,
        schema,
        samples,
        review,
        seed=seed,
    )
    peer = LLMPeer(
        build_adapter(config.models[config.roles.receiver], seed=seed),
        memory.for_agent(scope, "peer"),
        str(proposer_id),
        samples,
        review,
        seed=seed,
    )
    episode = uuid.uuid4()  # the evolving agents send no messages

    def tools(agent: uuid.UUID) -> AgentTools:
        return AgentTools(
            AgentContext(agent, population_id, episode), agent_sessions, store, runner
        )

    result = run_evolution(
        owner=owner,
        evaluator=evaluator,
        population_id=population_id,
        run_id=run_id,
        seed=seed,
        participants=[Participant(tools(proposer_id), proposer), Participant(tools(peer_id), peer)],
        trials=CodecTrials(owner, store, runner, REFERENCE),
        train_ids=ids["train"],
        validation_ids=ids["validation"],
        rules=config.promotion,
        settings=config.evolution,
        budgets=config.budgets,
        checkpoint=checkpoint,
    )
    with owner() as s:
        reg = Registry(s, store)
        active = reg.active(population_id)
        protocol = None
        if active is not None:
            v = s.get_one(m.ProtocolVersion, active)
            protocol = {"version": v.version_hash, "source": reg.source(active)}
        versions = [
            {"version": v.version_hash, "status": v.status, "rationale": v.rationale}
            for v in s.query(m.ProtocolVersion)
            .filter(m.ProtocolVersion.population_id == population_id)
            .order_by(m.ProtocolVersion.created_at)
        ]
    return {
        "arm": arm,
        "experiment_id": str(experiment_id),
        "population_id": str(population_id),
        "validation_task_ids": [str(t) for t in ids["validation"]],
        "stop_reason": result.stop_reason,
        "generations": [
            asdict(g) | {"active_before": str(g.active_before), "active_after": str(g.active_after)}
            for g in result.generations
        ],
        "tokens": {"proposer": proposer.tokens_used, "peer": peer.tokens_used},
        "versions": versions,
        "active": protocol,
        "transcripts": {"proposer": proposer.transcript, "peer": peer.transcript},
    }


def protocols_from(reports: list[dict[str, Any]]) -> dict[Arm, Protocol]:
    """Each evolving arm's protocol for the matched run: what its evolution left
    active, or the reference codec if nothing was promoted (recorded as such)."""
    out: dict[Arm, Protocol] = {}
    for r in reports:
        active = r["active"]
        if active:
            out[Arm(r["arm"])] = Protocol(active["version"], active["source"])
        else:
            from ace.registry import version_hash

            out[Arm(r["arm"])] = Protocol(version_hash(REFERENCE, {}, None), REFERENCE)
    return out


def write(out: Path, name: str, data: Any) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    path = out / name
    path.write_text(json.dumps(data, indent=2, default=str) + "\n")
    return path
