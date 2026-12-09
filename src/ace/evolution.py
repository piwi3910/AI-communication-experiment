"""The bounded evolution loop: generations of feedback, mutation and evaluation.

Each generation:

1. Samples training tasks (seeded by run seed and generation number) and runs
   them under the active protocol. The evaluator scores them and releases
   aggregate feedback to the population: accuracy and mean bytes, never answers.
2. Lets each mutator (scripted here, LLM agents later) act through its own agent
   tools: propose, test, negotiate, request promotion.
3. Has the evaluator evaluate every candidate that requested promotion, on
   private validation tasks, one transaction each (``evaluate_candidate``).
4. Archives the generation (``generations``): seed, sampled tasks, the active
   version before and after, the evaluations, the feedback, the spend, and, on
   the last generation, why the loop stopped.

The loop stops at ``max_generations``, when the run budget (tokens or wall clock)
is spent, or after ``plateau_generations`` generations without a promotion. The
final test split is never sampled and never reaches the evaluator here.
``replay_generation`` recomputes every decision of an archived generation from
its stored measurements and reports any difference.
"""

import random
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from ace.codecs.runner import CodecFailure, CodecRunner
from ace.codecs.session import Protocol as CodecProtocol
from ace.codecs.session import ProtocolSession
from ace.config import Budgets, Evolution, Promotion
from ace.db import models as m
from ace.evaluator.candidates import PublicTask, Trial, Trials, evaluate_candidate
from ace.evaluator.candidates import correct as is_correct
from ace.evaluator.objectives import Outcome, json_safe, judge
from ace.mcp.tools import AgentTools, Feedback
from ace.store import ArtifactStore

Sessions = Callable[[], Session]
ANSWERED = frozenset({"evaluated", "rejected", "activated", "quarantined"})


class Mutator(Protocol):
    def act(self, generation: int, tools: AgentTools, feedback: Feedback) -> None:
        """Propose, test, negotiate and request promotion through the tools."""
        ...


@dataclass
class Participant:
    tools: AgentTools
    mutator: Mutator


class CodecTrials:
    """Trials that run a protocol's codec on the task's semantic payload in the
    sandbox and let a deterministic receiver act on what it decoded. Used with
    scripted agents; LLM agents supply their own ``Trials``.

    Record tasks: the sender's record is sent; the receiver submits the decoded
    record. Referential tasks: the target's attributes are sent; the receiver picks
    the first candidate whose attributes all match."""

    def __init__(
        self,
        sessions: Sessions,
        store: ArtifactStore,
        runner: CodecRunner,
        baseline_source: str,
    ) -> None:
        self.sessions_factory = sessions
        self.store = store
        self.runner = runner
        self.baseline_source = baseline_source
        self.sessions: dict[uuid.UUID | None, ProtocolSession] = {}

    def _session(self, version_id: uuid.UUID | None) -> ProtocolSession:
        """One session per protocol, kept across its trials, so a stateful codec
        accumulates state and pays its dictionary once (on its first trial)."""
        if version_id not in self.sessions:
            if version_id is None:
                protocol = CodecProtocol("00" * 32, self.baseline_source)
            else:
                with self.sessions_factory() as s:
                    v = s.get_one(m.ProtocolVersion, version_id)
                    source = self.store.get(v.source_artifact_hash).decode()
                    protocol = CodecProtocol(v.version_hash, source)
            self.sessions[version_id] = ProtocolSession(protocol, self.runner)
        return self.sessions[version_id]

    def run(self, version_id: uuid.UUID | None, task: PublicTask) -> Trial:
        session = self._session(version_id)
        if task.family == "record":
            payload = {"record": task.sender_view["record"]}
        else:
            payload = {"target": task.sender_view["target"]}
        started = time.perf_counter()
        try:
            d = session.send(payload)
        except CodecFailure as e:
            return Trial(None, 0, 0, time.perf_counter() - started, 0.0, sandbox_error=e.code)
        latency = time.perf_counter() - started
        decoded = d.decoded
        if task.family == "record":
            action: dict[str, Any] = {"record": decoded.get("record")}
        else:
            target = decoded.get("target") or {}
            match = next(
                (
                    c["id"]
                    for c in task.receiver_view["candidates"]
                    if all(c.get(k) == v for k, v in target.items()) and target
                ),
                None,
            )
            action = {"id": match}
        return Trial(action, len(d.wire) + d.dictionary_bytes, 0, latency, 0.0)


@dataclass
class Spend:
    tokens: float = 0.0
    wire_bytes: float = 0.0
    trials: int = 0


class _Metered:
    """Counts what every trial spends, for the budget."""

    def __init__(self, inner: Trials, spend: Spend) -> None:
        self.inner = inner
        self.spend = spend

    def run(self, version_id: uuid.UUID | None, task: PublicTask) -> Trial:
        trial = self.inner.run(version_id, task)
        self.spend.tokens += trial.tokens or 0
        self.spend.wire_bytes += trial.wire_bytes
        self.spend.trials += 1
        return trial


@dataclass
class GenerationSummary:
    number: int
    active_before: uuid.UUID | None
    active_after: uuid.UUID | None
    decisions: dict[str, str] = field(default_factory=dict)
    stop_reason: str | None = None


@dataclass
class EvolutionResult:
    generations: list[GenerationSummary]
    stop_reason: str


def _active(s: Session, population_id: uuid.UUID) -> uuid.UUID | None:
    return s.scalar(
        select(m.ActiveProtocol.protocol_version_id).where(
            m.ActiveProtocol.population_id == population_id
        )
    )


def _requested(s: Session, population_id: uuid.UUID) -> list[uuid.UUID]:
    """Candidates with a promotion request not yet answered by an evaluation,
    rejection, activation or quarantine; oldest request first."""
    rows = s.execute(
        select(m.ProtocolEvent.protocol_version_id, m.ProtocolEvent.kind)
        .join(m.ProtocolVersion, m.ProtocolVersion.id == m.ProtocolEvent.protocol_version_id)
        .where(
            m.ProtocolVersion.population_id == population_id,
            m.ProtocolVersion.status == "candidate",
        )
        .order_by(m.ProtocolEvent.seq)
    ).all()
    pending: list[uuid.UUID] = []
    for vid, kind in rows:
        if kind == "promotion_requested" and vid not in pending:
            pending.append(vid)
        elif kind in ANSWERED and vid in pending:
            pending.remove(vid)
    return pending


def _check_splits(s: Session, ids: Sequence[uuid.UUID], split: str) -> None:
    splits = set(s.scalars(select(m.Task.split).where(m.Task.id.in_(ids))))
    if splits != {split}:
        raise ValueError(f"expected only {split} tasks, got {sorted(splits)}")


def run_evolution(
    *,
    owner: Sessions,
    evaluator: Sessions,
    population_id: uuid.UUID,
    run_id: uuid.UUID,
    seed: int,
    participants: Sequence[Participant],
    trials: Trials,
    train_ids: Sequence[uuid.UUID],
    validation_ids: Sequence[uuid.UUID],
    rules: Promotion,
    settings: Evolution,
    budgets: Budgets,
    checkpoint: Callable[[], None] | None = None,
) -> EvolutionResult:
    """Run generations until a stop condition. ``evaluator`` opens sessions on the
    evaluator role; ``owner`` on the controller's."""
    with owner() as s:
        _check_splits(s, train_ids, "train")
        _check_splits(s, validation_ids, "validation")
    spend = Spend()
    metered = _Metered(trials, spend)
    started = time.monotonic()
    summaries: list[GenerationSummary] = []
    without_promotion = 0
    stop: str | None = None
    for number in range(settings.max_generations):
        if checkpoint is not None:
            checkpoint()  # pause or cancel between generations
        gen_seed = random.Random(f"{seed}:{number}").getrandbits(63)
        sample = random.Random(gen_seed).sample(
            sorted(train_ids, key=str), min(settings.train_tasks_per_generation, len(train_ids))
        )
        with evaluator() as ev:
            before = _active(ev, population_id)
            feedback = _train_feedback(ev, population_id, before, sample, metered, number)
            ev.commit()
        for p in participants:
            used = getattr(p.mutator, "tokens_used", 0)
            p.mutator.act(number, p.tools, p.tools.get_experiment_feedback())
            spend.tokens += getattr(p.mutator, "tokens_used", 0) - used  # agents' own tokens
        decisions: dict[str, str] = {}
        evaluation_ids: list[str] = []
        with evaluator() as ev:
            pending = _requested(ev, population_id)
        for candidate in pending:
            with evaluator() as ev:
                result = evaluate_candidate(
                    ev,
                    population_id=population_id,
                    candidate_id=candidate,
                    run_id=run_id,
                    task_ids=validation_ids,
                    trials=metered,
                    rules=rules,
                )
                ev.commit()
            decisions[str(candidate)] = result.decision
            evaluation_ids.append(str(result.evaluation_id))
        with evaluator() as ev:
            after = _active(ev, population_id)
        without_promotion = 0 if after != before else without_promotion + 1
        if number + 1 >= settings.max_generations:
            stop = "max_generations"
        elif spend.tokens >= budgets.tokens or time.monotonic() - started >= (
            budgets.wall_clock_seconds
        ):
            stop = "budget"
        elif without_promotion >= settings.plateau_generations:
            stop = "plateau"
        summary = GenerationSummary(number, before, after, decisions, stop)
        summaries.append(summary)
        with owner() as s:
            s.add(
                m.Generation(
                    run_id=run_id,
                    population_id=population_id,
                    number=number,
                    seed=gen_seed,
                    active_before_id=before,
                    active_after_id=after,
                    record={
                        "train_task_ids": [str(t) for t in sample],
                        "validation_task_ids": [str(t) for t in validation_ids],
                        "feedback": feedback,
                        "evaluations": evaluation_ids,
                        "decisions": decisions,
                        "spend": {
                            "tokens": spend.tokens,
                            "wire_bytes": spend.wire_bytes,
                            "trials": spend.trials,
                            "wall_clock_seconds": round(time.monotonic() - started, 3),
                        },
                        "rules": rules.model_dump(),
                    },
                    stop_reason=stop,
                )
            )
            s.commit()
        if stop:
            break
    assert stop is not None
    return EvolutionResult(summaries, stop)


def _train_feedback(
    ev: Session,
    population_id: uuid.UUID,
    active: uuid.UUID | None,
    sample: Sequence[uuid.UUID],
    trials: Trials,
    generation: int,
) -> dict[str, Any]:
    """Run the sampled training tasks under the active protocol, score them as the
    evaluator, and release only aggregates to the population."""
    tasks = list(ev.scalars(select(m.Task).where(m.Task.id.in_(sample))))
    answers = {
        a.task_id: a.answer
        for a in ev.scalars(select(m.TaskAnswer).where(m.TaskAnswer.task_id.in_(sample)))
    }
    correct = 0
    wire = 0.0
    for task in tasks:
        public = PublicTask(task.id, task.family, task.sender_view, task.receiver_view)
        trial = trials.run(active, public)
        correct += is_correct(task.family, answers[task.id], trial.action)
        wire += trial.wire_bytes
    aggregates = {
        "generation": generation,
        "train_tasks": len(tasks),
        "train_accuracy": correct / len(tasks) if tasks else None,
        "mean_wire_bytes": wire / len(tasks) if tasks else None,
    }
    ev.add(m.ApprovedFeedback(population_id=population_id, aggregates=aggregates))
    return aggregates


@dataclass(frozen=True)
class ReplayDifference:
    evaluation_id: str
    what: str


def replay_generation(s: Session, generation_id: uuid.UUID) -> list[ReplayDifference]:
    """Recompute every evaluation of an archived generation from its stored
    per-task measurements and rules; return every difference (none when exact)."""
    gen = s.get_one(m.Generation, generation_id)
    rules = Promotion.model_validate(gen.record["rules"])
    diffs: list[ReplayDifference] = []
    for eid in gen.record["evaluations"]:
        ev = s.get_one(m.Evaluation, uuid.UUID(eid))
        d = ev.details
        if "outcomes" not in d:  # refused before trials: eligibility or quarantine
            continue
        base = [Outcome(**o) for o in d["outcomes"]["baseline"]]
        cand = [Outcome(**o) for o in d["outcomes"]["candidate"]]
        verdict = judge(
            base,
            cand,
            rules,
            candidate_one_time_bytes=sum(d["one_time_bytes"].values()),
            baseline_one_time_bytes=sum(d["baseline_one_time_bytes"].values()),
        )
        # the verdict alone said promote when the evaluator promoted, left it pending
        # for an operator, or an operator later decided on it
        judged = "promote" if ev.decision in ("promote", "pending") or "operator" in d else "reject"
        if verdict.decision != judged:
            diffs.append(ReplayDifference(eid, f"decision {verdict.decision} != {judged}"))
        if json_safe(verdict.improvement) != d["weighted_improvement"]:
            diffs.append(ReplayDifference(eid, "weighted improvement differs"))
        if verdict.details()["objectives"] != d["objectives"]:
            diffs.append(ReplayDifference(eid, "objectives differ"))
    return diffs
