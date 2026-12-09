"""Recording an episode: always to a local run directory, and to PostgreSQL when a
database is configured.

The local record is enough to inspect a mock run on a fresh checkout. The database
record is the experiment's system of record: experiment and run (with the config
hash), agents, task and its separately stored answer, episode (with the receiver's
action), messages, artifacts and metrics, written in one transaction. The score is
not written here: the evaluator writes it, on its own credentials
(``ace.evaluator.service``).
"""

import json
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ace.accounting import ledger
from ace.config import ExperimentConfig, new_experiment, new_run
from ace.db import models as m
from ace.episode import EpisodeResult
from ace.models import Usage
from ace.repro import repro_metadata
from ace.store import ArtifactStore
from ace.tasks.splits import SplitTask


def _agent_tokens(result: EpisodeResult) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for role, agent in (("sender", result.sender), ("receiver", result.receiver)):
        if agent is None:  # the control arm runs no sender
            continue
        usages = [c.usage for c in agent.completions]
        out[role] = {
            "calls": len(usages),
            "provenance": sorted({u.provenance for u in usages}),
            "input_tokens": _sum(usages, "input_tokens"),
            "output_tokens": _sum(usages, "output_tokens"),
            "reasoning_tokens": _sum(usages, "reasoning_tokens"),
            "stop_reason": str(agent.stop_reason),
        }
    return out


def _sum(usages: list[Usage], attr: str) -> int | None:
    values = [getattr(u, attr) for u in usages]
    return None if not values or any(v is None for v in values) else sum(values)


def summary(result: EpisodeResult) -> dict[str, Any]:
    return {
        "episode_id": result.episode_id,
        "run_id": result.run_id,
        "arm": str(result.arm),
        "seed": result.seed,
        "config_hash": result.config_hash,
        "task_id": result.task.id,
        "family": result.task.family,
        "success": result.success,
        "accuracy": result.score.accuracy,
        "action": result.action,
        "messages": [
            {
                "seq": s.seq,
                "text": s.text,
                "payload_hash": s.payload_hash,
                "raw_bytes": s.raw_bytes,
                "wire_bytes": s.wire_bytes,
                "framing_bytes": s.framing_bytes,
                "codec": s.codec,
                "outcome": s.outcome,
            }
            for s in result.messages
        ],
        "rejected": [r.__dict__ for r in result.rejected],
        "tokens": _agent_tokens(result),
        "seconds": round(result.seconds, 3),
        "trace_hash": result.trace_hash,
    }


def write_local(result: EpisodeResult, root: Path) -> Path:
    path = root / "runs" / result.run_id / "episode.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = summary(result) | {"answer": result.task.answer}
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    return path


def _artifact(session: Session, store: ArtifactStore, digest: str, media_type: str) -> None:
    size = len(store.get(digest))
    session.execute(
        insert(m.Artifact)
        .values(hash=digest, size_bytes=size, media_type=media_type)
        .on_conflict_do_nothing(index_elements=["hash"])
    )


def _metric(
    run_id: uuid.UUID,
    episode_id: uuid.UUID,
    name: str,
    value: float | None,
    unit: str,
    provenance: str,
    message_id: uuid.UUID | None = None,
) -> m.Metric:
    if value is None:
        provenance = "missing"
    return m.Metric(
        run_id=run_id,
        episode_id=episode_id,
        message_id=message_id,
        name=name,
        value=value,
        unit=unit,
        provenance=provenance,
    )


class Recorder:
    """Writes episodes of one experiment: the experiment once, one run per (arm, seed)
    with its population and agents, and each task (with its separately stored answer)
    once, shared by every arm that runs it. Rows are flushed level by level: no ORM
    relationships are declared, so the unit of work cannot order inserts itself."""

    def __init__(self, session: Session, config: ExperimentConfig, store: ArtifactStore) -> None:
        self.session = session
        self.config = config
        self.store = store
        self._experiment: m.Experiment | None = None
        self._runs: dict[tuple[str, int], tuple[uuid.UUID, dict[str, m.Agent]]] = {}
        self._tasks: dict[str, uuid.UUID] = {}
        self._adopted: dict[tuple[str, int], uuid.UUID] = {}
        self._population_names: dict[tuple[str, int], str] = {}

    @classmethod
    def for_launched_run(
        cls,
        session: Session,
        config: ExperimentConfig,
        store: ArtifactStore,
        *,
        experiment: m.Experiment,
        run_id: uuid.UUID,
        label: str,
        seed: int,
        tasks: dict[str, uuid.UUID],
        population: str | None = None,
    ) -> "Recorder":
        """Record into an experiment, run and tasks that ``ace.launch`` created.
        ``population`` names the run's population (a variant needs its own)."""
        recorder = cls(session, config, store)
        recorder._experiment = experiment
        recorder._adopted[(label, seed)] = run_id
        name = population or f"{label}/seed-{seed}"
        recorder._population_names[(label, seed)] = name
        # A resumed run (its worker died) keeps the population and agents it had.
        existing = session.scalar(
            select(m.Population.id).where(
                m.Population.experiment_id == experiment.id, m.Population.name == name
            )
        )
        if existing is not None:
            agents = {
                a.role: a
                for a in session.scalars(select(m.Agent).where(m.Agent.population_id == existing))
            }
            recorder._runs[(label, seed)] = (run_id, agents)
        recorder._tasks.update(tasks)
        return recorder

    @property
    def experiment_id(self) -> uuid.UUID:
        if self._experiment is None:
            experiment = new_experiment(self.config)
            experiment.id = uuid.uuid4()
            self.session.add(experiment)
            self.session.flush()
            self._experiment = experiment
        return self._experiment.id

    def _run(
        self,
        result: EpisodeResult,
        run_id: uuid.UUID | None,
        config: ExperimentConfig,
        label: str,
    ) -> tuple[uuid.UUID, dict[str, m.Agent]]:
        key = (label, result.seed)
        if key not in self._runs:
            experiment_id = self.experiment_id
            assert self._experiment is not None
            if key in self._adopted:
                run_id = self._adopted[key]
            else:
                run = new_run(self._experiment, config, result.arm, result.seed)
                run.id = run_id or uuid.uuid4()
                run.idempotency_key = f"{experiment_id}:{label}:{result.seed}"
                run.status = "succeeded"
                self.session.add(run)
                run_id = run.id
            population = m.Population(
                id=uuid.uuid4(),
                experiment_id=experiment_id,
                name=self._population_names.get(key, f"{label}/seed-{result.seed}"),
            )
            self.session.add(population)
            self.session.flush()
            agents = {
                role: m.Agent(id=uuid.uuid4(), population_id=population.id, role=role, model=model)
                for role, model in result.agent_models.items()
            }
            self.session.add_all(agents.values())
            self.session.flush()
            assert run_id is not None
            self._runs[key] = (run_id, agents)
        return self._runs[key]

    def _task(self, result: EpisodeResult, split: str) -> uuid.UUID:
        if result.task.id not in self._tasks:
            task = m.Task(
                id=uuid.uuid4(),
                family=result.task.family,
                generator_version=result.task.generator_version,
                seed=result.task.seed,
                split=split,
                sender_view=result.task.sender_view,
                receiver_view=result.task.receiver_view,
            )
            self.session.add(task)
            self.session.flush()
            self.session.add(m.TaskAnswer(task_id=task.id, answer=result.task.answer))
            self._tasks[result.task.id] = task.id
        return self._tasks[result.task.id]

    def episode(
        self,
        result: EpisodeResult,
        *,
        split_task: SplitTask | None = None,
        run_id: uuid.UUID | None = None,
        config: ExperimentConfig | None = None,
        label: str | None = None,
    ) -> uuid.UUID:
        """Write one episode; returns the run it belongs to. ``config`` and ``label``
        name an arm variant (e.g. arm C with another codec) that gets its own run,
        stamped with the variant's config hash."""
        config = config or self.config
        run_id, agents = self._run(result, run_id, config, label or str(result.arm))
        # A task outside any split plan (a single ad-hoc episode) is stored as training.
        task_id = self._task(result, split_task.split if split_task else "train")
        repro = repro_metadata(
            config,
            result,
            split=split_task.split if split_task else None,
            held_out=split_task.held_out if split_task else None,
        )
        _write_episode(self.session, self.store, config, result, run_id, task_id, agents, repro)
        return run_id


def persist(
    session: Session, config: ExperimentConfig, result: EpisodeResult, store: ArtifactStore
) -> None:
    """Write a single episode as its own experiment and run, in the caller's transaction."""
    Recorder(session, config, store).episode(result, run_id=uuid.UUID(result.run_id))


PROVENANCE_FIELD = {
    "provider_reported": "provider",
    "estimated": "estimated",
    "missing": "provider",
}


def _model_metrics(
    run_id: uuid.UUID, episode_id: uuid.UUID, result: EpisodeResult, config: ExperimentConfig
) -> list[m.Metric]:
    """Per role: tokens split by provenance into distinct metrics (``tokens.provider.*``
    vs ``tokens.estimated.*``), model-call time, calls, retries and cost. A count the
    provider did not report, or a price that is not configured, is missing, not zero."""
    out: list[m.Metric] = []
    for role, agent in (("sender", result.sender), ("receiver", result.receiver)):
        if agent is None:
            continue
        endpoint = config.models[getattr(config.roles, role)]
        completions = agent.completions
        groups: dict[str, list[Usage]] = {}
        for c in completions:
            groups.setdefault(PROVENANCE_FIELD[c.usage.provenance], []).append(c.usage)
        for field_, usages in groups.items():
            prov = "estimated" if field_ == "estimated" else "provider_reported"
            for kind in ("input_tokens", "output_tokens", "reasoning_tokens"):
                value = _sum(usages, kind)
                name = f"tokens.{field_}.{role}.{kind.removesuffix('_tokens')}"
                out.append(_metric(run_id, episode_id, name, value, "tokens", prov))
        out += [
            _metric(
                run_id, episode_id, f"model.{role}.calls", len(completions), "count", "measured"
            ),
            _metric(
                run_id,
                episode_id,
                f"model.{role}.retries",
                sum(c.record.retries for c in completions),
                "count",
                "measured",
            ),
            _metric(
                run_id,
                episode_id,
                f"latency.{role}.model_seconds",
                sum(c.record.latency_seconds for c in completions) if completions else None,
                "seconds",
                "measured",
            ),
        ]
        provider = groups.get("provider", [])
        priced = (
            endpoint.price_per_million_input is not None
            and endpoint.price_per_million_output is not None
            and "estimated" not in groups
        )
        tokens_in = _sum(provider, "input_tokens")
        tokens_out = _sum(provider, "output_tokens")
        cost = None
        if priced and tokens_in is not None and tokens_out is not None:
            assert endpoint.price_per_million_input is not None
            assert endpoint.price_per_million_output is not None
            cost = (
                tokens_in * endpoint.price_per_million_input
                + tokens_out * endpoint.price_per_million_output
            ) / 1e6
        out.append(_metric(run_id, episode_id, f"cost.{role}", cost, "currency", "estimated"))
    return out


def _write_episode(
    session: Session,
    store: ArtifactStore,
    config: ExperimentConfig,
    result: EpisodeResult,
    run_id: uuid.UUID,
    task_id: uuid.UUID,
    agents: dict[str, m.Agent],
    repro: dict[str, Any],
) -> None:
    _artifact(session, store, result.trace_hash, "application/json")
    for s in result.messages:
        media = "text/plain; charset=utf-8" if s.codec == "text" else "application/x-ace-frame"
        _artifact(session, store, s.payload_hash, media)

    episode_id = uuid.UUID(result.episode_id)
    session.add(
        m.Episode(
            id=episode_id,
            run_id=run_id,
            task_id=task_id,
            action=result.action,
            repro=repro,
            trace_artifact_hash=result.trace_hash,
        )
    )
    session.flush()

    metrics: list[m.Metric] = []
    for s in result.messages:
        message = m.Message(
            id=uuid.uuid4(),
            episode_id=episode_id,
            seq=s.seq,
            sender_agent_id=agents["sender"].id,
            recipient_agent_id=agents["receiver"].id,
            payload_artifact_hash=s.payload_hash,
            raw_bytes=s.raw_bytes,
            wire_bytes=s.wire_bytes,
            framing_bytes=s.framing_bytes,
            codec=s.codec,
            outcome=s.outcome,
        )
        session.add(message)
        metrics += [
            _metric(run_id, episode_id, "raw_bytes", s.raw_bytes, "bytes", "measured", message.id),
            _metric(
                run_id, episode_id, "wire_bytes", s.wire_bytes, "bytes", "measured", message.id
            ),
        ]
    session.flush()

    metrics += _model_metrics(run_id, episode_id, result, config)
    for s in result.messages:
        if s.codec_cpu_seconds is not None:
            metrics.append(
                _metric(
                    run_id,
                    episode_id,
                    "codec.cpu_seconds",
                    s.codec_cpu_seconds,
                    "seconds",
                    "measured",
                )
            )
        if s.codec_peak_bytes is not None:
            metrics.append(
                _metric(
                    run_id, episode_id, "codec.peak_bytes", s.codec_peak_bytes, "bytes", "measured"
                )
            )
    metrics.append(
        _metric(run_id, episode_id, "episode_seconds", result.seconds, "seconds", "measured")
    )
    metrics.append(
        _metric(run_id, episode_id, "rejected_sends", len(result.rejected), "count", "measured")
    )
    if result.probe:  # 1 when the probed receiver could not decode the message
        metrics.append(
            _metric(
                run_id,
                episode_id,
                "probe.undecodable",
                int(bool(result.probe["undecodable"])),
                "count",
                "measured",
            )
        )
    bytes_ = ledger(result.messages, **result.one_time)
    for name, value in (
        ("raw", bytes_.raw),
        ("framing", bytes_.framing),
        ("body", bytes_.body),
        ("wire", bytes_.wire),
        ("dictionary", bytes_.dictionary),
        ("setup", bytes_.setup),
        ("negotiation", bytes_.negotiation),
        ("amortized_total", bytes_.amortized_total),
    ):
        metrics.append(_metric(run_id, episode_id, f"bytes.{name}", value, "bytes", "measured"))
    for role, size in result.notes_bytes.items():  # arm D: private, never transmitted
        metrics.append(
            _metric(run_id, episode_id, f"memory.notes_bytes.{role}", size, "bytes", "measured")
        )
    session.add_all(metrics)
    session.flush()
