"""Independent evaluation of a candidate protocol on private validation tasks.

The evaluator (role ``ace_evaluator``) runs the whole decision in one transaction:

1. Eligibility: the version is a candidate, no peer rejected it, and every
   co-proposer accepted it.
2. Trials: for each private validation task, the controller-supplied ``Trials``
   runs the agents under the active protocol and under the candidate. It gets the
   task's public views only, never the answer, and returns the receiver's action
   with measured costs. The evaluator scores each action against the answer it
   reads itself.
3. Safety: a candidate that runs out of fuel, memory or time in the sandbox is
   quarantined, with the reason recorded.
4. Verdict: the accuracy floor and objectives (``ace.evaluator.objectives``),
   with dictionary and negotiation bytes amortized into the candidate's wire bytes.
5. Outcome: an ``evaluations`` row with every measurement. A passing candidate is
   activated in the same transaction, or left pending when the run requires
   manual approval, until an operator decides (``apply_operator_decision``).

Only validation-split tasks are accepted. The final test set never informs a
promotion decision.
"""

import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ace.config import Promotion
from ace.db import models as m
from ace.evaluator.objectives import Outcome, Verdict, judge
from ace.evaluator.promotion import ACTOR, PromotionRefused, activate
from ace.evaluator.scoring import score_record, score_referential

UNSAFE = frozenset({"E_FUEL", "E_MEMORY", "E_TIMEOUT"})


@dataclass(frozen=True)
class PublicTask:
    """What the trial runner may see of a task: never its answer."""

    id: uuid.UUID
    family: str
    sender_view: dict[str, Any]
    receiver_view: dict[str, Any]


@dataclass(frozen=True)
class Trial:
    action: dict[str, Any] | None
    wire_bytes: float
    tokens: float | None = None
    latency_seconds: float | None = None
    cost: float | None = None
    sandbox_error: str | None = None


class Trials(Protocol):
    def run(self, version_id: uuid.UUID | None, task: PublicTask) -> Trial:
        """Run one episode of ``task`` with ``version_id`` (None: the population's
        baseline when nothing is active yet)."""
        ...


@dataclass(frozen=True)
class CandidateResult:
    evaluation_id: uuid.UUID | None
    decision: str  # promote, reject, quarantine or pending
    reasons: list[str]
    verdict: Verdict | None = None


def correct(family: str, answer: dict[str, Any], action: dict[str, Any] | None) -> bool:
    action = action or {}
    if family == "referential":
        choice = action.get("id")
        return score_referential(answer, choice if isinstance(choice, str) else None).success
    record = action.get("record")
    return score_record(answer, record if isinstance(record, dict) else None).success


def _event(s: Session, version_id: uuid.UUID, kind: str, details: dict[str, Any]) -> None:
    s.add(m.ProtocolEvent(protocol_version_id=version_id, kind=kind, actor=ACTOR, details=details))


def eligibility(s: Session, version_id: uuid.UUID) -> list[str]:
    """Reasons the candidate may not be promoted, from its proposals and negotiation."""
    reasons: list[str] = []
    proposals = list(
        s.scalars(select(m.Proposal).where(m.Proposal.protocol_version_id == version_id))
    )
    proposal_ids = [p.id for p in proposals]
    decisions = (
        s.execute(
            select(m.Negotiation.peer_agent_id, m.Negotiation.decision)
            .where(m.Negotiation.proposal_id.in_(proposal_ids))
            .order_by(m.Negotiation.created_at)
        ).all()
        if proposal_ids
        else []
    )
    latest = {peer: decision for peer, decision in decisions}
    rejected_by = sorted(str(p) for p, d in latest.items() if d == "reject")
    if rejected_by:
        reasons.append(f"rejected in negotiation by {', '.join(rejected_by)}")
    for p in proposals:
        for co in p.co_proposers:
            if latest.get(uuid.UUID(co)) != "accept":
                reasons.append(f"joint proposal not yet accepted by co-proposer {co}")
    return reasons


def one_time_bytes(s: Session, version: m.ProtocolVersion) -> dict[str, int]:
    dictionary = 0
    if version.dictionary_artifact_hash:
        dictionary = (
            s.scalar(
                select(m.Artifact.size_bytes).where(
                    m.Artifact.hash == version.dictionary_artifact_hash
                )
            )
            or 0
        )
    negotiation = (
        s.scalar(
            select(func.coalesce(func.sum(m.Negotiation.traffic_bytes), 0))
            .join(m.Proposal, m.Proposal.id == m.Negotiation.proposal_id)
            .where(m.Proposal.protocol_version_id == version.id)
        )
        or 0
    )
    return {"dictionary": int(dictionary), "negotiation": int(negotiation)}


def evaluate_candidate(
    s: Session,
    *,
    population_id: uuid.UUID,
    candidate_id: uuid.UUID,
    run_id: uuid.UUID,
    task_ids: Sequence[uuid.UUID],
    trials: Trials,
    rules: Promotion,
) -> CandidateResult:
    """Evaluate, decide and (if passing and allowed) activate, in the caller's
    transaction. The caller commits; any exception leaves nothing behind."""
    version = s.execute(
        select(m.ProtocolVersion).where(m.ProtocolVersion.id == candidate_id).with_for_update()
    ).scalar_one_or_none()
    if version is None or version.population_id != population_id:
        raise PromotionRefused("the candidate is not part of this population")
    if version.status != "candidate":
        raise PromotionRefused(f"a {version.status} version cannot be evaluated")
    tasks = list(s.scalars(select(m.Task).where(m.Task.id.in_(task_ids))))
    if len(tasks) != len(set(task_ids)) or not tasks:
        raise PromotionRefused("unknown validation tasks")
    if any(t.split != "validation" for t in tasks):
        raise PromotionRefused("only validation tasks may inform a promotion decision")

    blocked = eligibility(s, candidate_id)
    if blocked:
        return _record(s, version, run_id, "reject", blocked, None, {})

    baseline_id = s.scalar(
        select(m.ActiveProtocol.protocol_version_id).where(
            m.ActiveProtocol.population_id == population_id
        )
    )
    answers = {
        a.task_id: a.answer
        for a in s.scalars(select(m.TaskAnswer).where(m.TaskAnswer.task_id.in_(task_ids)))
    }
    base: list[Outcome] = []
    cand: list[Outcome] = []
    for task in sorted(tasks, key=lambda t: str(t.id)):
        public = PublicTask(task.id, task.family, task.sender_view, task.receiver_view)
        for version_id, out in ((baseline_id, base), (candidate_id, cand)):
            trial = trials.run(version_id, public)
            if version_id == candidate_id and trial.sandbox_error in UNSAFE:
                reason = f"unsafe in the sandbox: {trial.sandbox_error}"
                s.execute(
                    update(m.ProtocolVersion)
                    .where(m.ProtocolVersion.id == candidate_id)
                    .values(status="quarantined")
                )
                _event(s, candidate_id, "quarantined", {"stage": "evaluation", "reason": reason})
                return _record(s, version, run_id, "quarantine", [reason], None, {})
            out.append(
                Outcome(
                    str(task.id),
                    correct(task.family, answers[task.id], trial.action),
                    trial.wire_bytes,
                    trial.tokens,
                    trial.latency_seconds,
                    trial.cost,
                )
            )
    costs = one_time_bytes(s, version)
    baseline_costs = (
        one_time_bytes(s, s.get_one(m.ProtocolVersion, baseline_id)) if baseline_id else {}
    )
    verdict = judge(
        base,
        cand,
        rules,
        candidate_one_time_bytes=sum(costs.values()),
        baseline_one_time_bytes=sum(baseline_costs.values()),
    )
    extra = {
        # every per-task measurement, so the decision can be replayed exactly
        "outcomes": {"baseline": [asdict(o) for o in base], "candidate": [asdict(o) for o in cand]},
        "baseline_one_time_bytes": baseline_costs,
        "baseline_version_id": str(baseline_id) if baseline_id else None,
        "one_time_bytes": costs,
        "tasks": len(tasks),
        "rules": rules.model_dump(),
    }
    decision = verdict.decision
    if decision == "promote" and rules.manual_approval:
        decision = "pending"
    result = _record(s, version, run_id, decision, verdict.reasons, verdict, extra)
    if decision == "promote":
        activate(s, population_id, candidate_id, {"evaluation_id": str(result.evaluation_id)})
    return result


def _record(
    s: Session,
    version: m.ProtocolVersion,
    run_id: uuid.UUID,
    decision: str,
    reasons: list[str],
    verdict: Verdict | None,
    extra: dict[str, Any],
) -> CandidateResult:
    details = {**(verdict.details() if verdict else {"reasons": reasons}), **extra}
    evaluation = m.Evaluation(
        id=uuid.uuid4(),
        protocol_version_id=version.id,
        run_id=run_id,
        split="validation",
        accuracy=verdict.accuracy.candidate if verdict else None,
        decision=decision,
        details=details,
    )
    s.add(evaluation)
    if decision == "reject":
        s.execute(
            update(m.ProtocolVersion)
            .where(m.ProtocolVersion.id == version.id)
            .values(status="rejected")
        )
    _event(
        s,
        version.id,
        "rejected" if decision == "reject" else "evaluated",
        {"evaluation_id": str(evaluation.id), "decision": decision, "reasons": reasons},
    )
    s.flush()
    return CandidateResult(evaluation.id, decision, reasons, verdict)


def apply_operator_decision(s: Session, evaluation_id: uuid.UUID) -> str:
    """Act on an operator's decision about a pending evaluation. Returns the new
    evaluation decision. Without an operator decision nothing changes."""
    evaluation = s.execute(
        select(m.Evaluation).where(m.Evaluation.id == evaluation_id).with_for_update()
    ).scalar_one_or_none()
    if evaluation is None or evaluation.decision != "pending":
        raise PromotionRefused("no pending evaluation with that id")
    operator = s.scalar(
        select(m.OperatorDecision).where(m.OperatorDecision.evaluation_id == evaluation_id)
    )
    if operator is None:
        return "pending"
    version = s.get_one(m.ProtocolVersion, evaluation.protocol_version_id)
    note = {"operator": operator.operator, "note": operator.note}
    if operator.decision == "approve":
        activate(
            s,
            version.population_id,
            version.id,
            {"evaluation_id": str(evaluation_id), "approved_by": operator.operator},
        )
        evaluation.decision = "promote"
    else:
        evaluation.decision = "reject"
        s.execute(
            update(m.ProtocolVersion)
            .where(m.ProtocolVersion.id == version.id)
            .values(status="rejected")
        )
        _event(s, version.id, "rejected", {"evaluation_id": str(evaluation_id), **note})
    evaluation.details = {**evaluation.details, "operator": {**note, "decision": operator.decision}}
    s.flush()
    return evaluation.decision
