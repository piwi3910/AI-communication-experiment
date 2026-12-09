"""Arm G: competing populations, with optional controlled protocol migration.

Each population evolves its own stateless codec (as arm E does), in isolation:

- its own population row and protocol registry (every version, proposal and
  activation is scoped by population id), its own agents, its own agent memory
  scope, and its own training and validation task rows;
- agent tools are bound to one population (``AgentContext.population_id``), so an
  agent cannot inspect, test, propose or negotiate another population's versions.

Then they compete: the evaluator's record of each population's active version
(accuracy first, then mean wire bytes on validation) picks the winner. With
migration enabled, the platform proposes the winner's protocol to every other
population, records a ``migrated`` event on the new version (where it came from and
its bytes), and that population's evaluator decides whether to adopt it, by the
usual promotion rules. The migrated bytes (source plus dictionary, per target
population) are a cost of arm G: they are charged to its first message as setup.

The arm then plays its episodes with the winning protocol.
"""

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from ace.codecs.runner import CodecRunner
from ace.codecs.session import Protocol
from ace.config import ExperimentConfig
from ace.db import models as m
from ace.db import shared_engine
from ace.store import ArtifactStore


def _score(s: Any, version_id: uuid.UUID) -> tuple[float, float]:
    """(accuracy, -wire bytes) from the evaluator's promotion of the version:
    higher is better. A version never evaluated scores lowest."""
    ev = s.scalars(
        select(m.Evaluation)
        .where(m.Evaluation.protocol_version_id == version_id, m.Evaluation.decision == "promote")
        .order_by(m.Evaluation.created_at.desc())
    ).first()
    if ev is None:
        return (-1.0, float("-inf"))
    wire = (ev.details.get("objectives") or {}).get("wire_bytes", {}).get("candidate")
    return (ev.accuracy or 0.0, -float(wire) if isinstance(wire, int | float) else float("-inf"))


def compete(
    config: ExperimentConfig,
    *,
    seed: int,
    experiment_id: uuid.UUID,
    run_id: uuid.UUID,
    owner_url: str,
    evaluator_url: str,
    agent_url: str,
    store: ArtifactStore,
    runner: CodecRunner,
    out: Path,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    from ace.config import ArmGSettings
    from ace.evolve import evolve_arm

    settings = config.arm_settings.G or ArmGSettings()
    owner = sessionmaker(shared_engine(owner_url))
    chosen: list[tuple[uuid.UUID, list[uuid.UUID]]] = []
    tokens: dict[str, Any] = {}
    kept: list[str] = []
    for i in range(1, settings.populations + 1):
        name = f"G/p{i}/seed-{seed}"
        with owner() as s:
            existing = s.scalar(
                select(m.Population.id).where(
                    m.Population.experiment_id == experiment_id, m.Population.name == name
                )
            )
            if existing is not None:  # a resumed run: this population already evolved
                chosen.append((existing, validation_ids(s, existing)))
                kept.append(name)
                continue
        r = evolve_arm(
            config,
            "E",
            owner_url=owner_url,
            evaluator_url=evaluator_url,
            agent_url=agent_url,
            store=store,
            runner=runner,
            out=out / f"p{i}",
            experiment_id=experiment_id,
            run_id=run_id,
            checkpoint=checkpoint,
            seed=seed,
            population_name=name,
        )
        chosen.append(
            (uuid.UUID(r["population_id"]), [uuid.UUID(x) for x in r["validation_task_ids"]])
        )
        tokens[r["population_id"]] = r["tokens"]
    # a population that never reached an evaluation has no recorded validation
    # tasks; it is validated on the same generated split as the others
    fallback = next((ids for _, ids in chosen if ids), [])
    chosen = [(pid, ids or fallback) for pid, ids in chosen]
    outcome = settle(
        config,
        chosen,
        run_id=run_id,
        owner=owner,
        evaluator=sessionmaker(shared_engine(evaluator_url)),
        store=store,
        runner=runner,
        migration=settings.migration,
        tokens=tokens,
    )
    return {**outcome, "kept_after_interruption": kept}


def validation_ids(s: Any, population_id: uuid.UUID) -> list[uuid.UUID]:
    """The validation tasks the evaluator used for a population, from the outcomes
    its evaluations recorded (for a population evolved before an interruption)."""
    evaluations = s.scalars(
        select(m.Evaluation)
        .join(m.ProtocolVersion, m.ProtocolVersion.id == m.Evaluation.protocol_version_id)
        .where(m.ProtocolVersion.population_id == population_id)
        .order_by(m.Evaluation.created_at.desc())
    )
    for ev in evaluations:  # some (refused, quarantined) ran no trials
        outcomes = ((ev.details or {}).get("outcomes") or {}).get("candidate") or []
        if outcomes:
            return list(dict.fromkeys(uuid.UUID(o["task_id"]) for o in outcomes))
    return []


def settle(
    config: ExperimentConfig,
    populations: list[tuple[uuid.UUID, list[uuid.UUID]]],
    *,
    run_id: uuid.UUID,
    owner: Any,
    evaluator: Any,
    store: ArtifactStore,
    runner: CodecRunner,
    migration: bool,
    tokens: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Rank the populations by their active versions and, with ``migration``,
    propose the winner's protocol to every other population (``populations`` pairs
    each population with its validation task ids)."""
    from ace.evaluator.candidates import evaluate_candidate
    from ace.evolution import CodecTrials
    from ace.evolve import REFERENCE
    from ace.registry import Registry, version_hash

    standings = []
    with owner() as s:
        reg = Registry(s, store)
        for pid, _ in populations:
            active = reg.active(pid)
            standings.append(
                {
                    "population": str(pid),
                    "name": s.get_one(m.Population, pid).name,
                    "active": str(active) if active else None,
                    "score": list(_score(s, active)) if active else None,
                    "versions": s.scalar(
                        select(func.count()).where(m.ProtocolVersion.population_id == pid)
                    ),
                    "tokens": (tokens or {}).get(str(pid)),
                }
            )
    ranked = sorted(
        (x for x in standings if x["active"]), key=lambda x: tuple(x["score"]), reverse=True
    )
    reference = Protocol(version_hash(REFERENCE, {}, None), REFERENCE)
    if not ranked:
        return {
            "populations": standings,
            "winner": None,
            "migrations": [],
            "migration_bytes": 0,
            "protocol": reference,
        }
    winner = ranked[0]
    with owner() as s:
        reg = Registry(s, store)
        v = s.get_one(m.ProtocolVersion, uuid.UUID(winner["active"]))
        source = reg.source(v.id)
        schema = v.schema
        dictionary = store.get(v.dictionary_artifact_hash) if v.dictionary_artifact_hash else b""
        protocol = Protocol(v.version_hash, source, dictionary=dictionary)
    migrations = []
    if migration:
        trials = CodecTrials(owner, store, runner, REFERENCE)
        for (target, validation), standing in zip(populations, standings, strict=True):
            if standing is winner:
                continue
            size = len(source.encode()) + len(dictionary)
            with owner() as s, s.begin():
                reg = Registry(s, store)
                proposal = reg.propose(
                    target,
                    source,
                    schema,
                    rationale=f"migrated from {winner['name']} (version {v.version_hash[:12]})",
                    dictionary=dictionary or None,
                )
                if proposal.created:  # a resumed settle must not record it twice
                    reg.record(
                        proposal.version_id,
                        "migrated",
                        {
                            "from_population": winner["population"],
                            "from_version": v.version_hash,
                            "bytes": size,
                        },
                    )
            decision = None
            # a candidate not yet decided, including one proposed before an
            # interruption, goes to the target's evaluator
            if proposal.status == "candidate":
                with evaluator() as es, es.begin():
                    result = evaluate_candidate(
                        es,
                        population_id=target,
                        candidate_id=proposal.version_id,
                        run_id=run_id,
                        task_ids=validation,
                        trials=trials,
                        rules=config.promotion,
                    )
                    decision = result.decision
            migrations.append(
                {
                    "to_population": str(target),
                    "version": str(proposal.version_id),
                    "bytes": size,
                    "decision": decision or proposal.status,
                }
            )
    return {
        "populations": standings,
        "winner": winner["population"],
        "migrations": migrations,
        "migration_bytes": sum(x["bytes"] for x in migrations),
        "protocol": protocol,
    }
