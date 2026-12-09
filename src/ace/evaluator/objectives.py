"""Candidate scoring: an accuracy floor with confidence, separate objectives, and a
Pareto frontier. Pure functions; the evaluator feeds them outcomes it scored itself.

Accuracy is a non-inferiority test on paired outcomes (the same validation tasks
under the baseline and the candidate): with d_i = correct_candidate - correct_baseline,
the one-sided lower confidence bound of mean(d) must be at least -tolerance. Each
objective (wire bytes, tokens, latency, cost) is reported as its own mean and
relative change; weights only decide whether the change is worth promoting.
"""

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from scipy import stats

from ace.config import Objective, Promotion

OBJECTIVES: tuple[Objective, ...] = ("wire_bytes", "tokens", "latency_seconds", "cost")


@dataclass(frozen=True)
class Outcome:
    """One validation task under one protocol, as the evaluator measured it."""

    task_id: str
    correct: bool
    wire_bytes: float
    tokens: float | None = None
    latency_seconds: float | None = None
    cost: float | None = None


@dataclass(frozen=True)
class AccuracyFloor:
    baseline: float
    candidate: float
    difference: float
    lower_bound: float
    tolerance: float
    confidence: float
    n: int

    @property
    def passed(self) -> bool:
        return self.lower_bound >= -self.tolerance


@dataclass(frozen=True)
class ObjectiveChange:
    baseline: float | None
    candidate: float | None

    @property
    def relative(self) -> float | None:
        """Relative reduction: positive is better (smaller). None if unmeasured."""
        if self.baseline is None or self.candidate is None:
            return None
        if self.baseline == 0:
            return 0.0 if self.candidate == 0 else -math.inf
        return (self.baseline - self.candidate) / self.baseline


@dataclass(frozen=True)
class Verdict:
    decision: str  # "promote" or "reject"
    reasons: list[str]
    accuracy: AccuracyFloor
    objectives: dict[str, ObjectiveChange]
    improvement: float
    pareto: dict[str, bool] = field(default_factory=dict)

    def details(self) -> dict[str, Any]:
        """JSON-safe: infinities (one task, a zero baseline) become strings."""
        details: dict[str, Any] = json_safe(
            {
                "reasons": self.reasons,
                "accuracy": {**asdict(self.accuracy), "passed": self.accuracy.passed},
                "objectives": {
                    k: {"baseline": v.baseline, "candidate": v.candidate, "relative": v.relative}
                    for k, v in self.objectives.items()
                },
                "weighted_improvement": self.improvement,
                "pareto_optimal": self.pareto,
            }
        )
        return details


def json_safe(value: Any) -> Any:
    """Replace non-finite floats with "inf", "-inf" or "nan", recursively, so the
    value fits JSON and PostgreSQL jsonb."""
    if isinstance(value, float) and not math.isfinite(value):
        return "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(v) for v in value]
    return value


def accuracy_floor(
    baseline: Sequence[Outcome], candidate: Sequence[Outcome], rules: Promotion
) -> AccuracyFloor:
    pairs = _paired(baseline, candidate)
    n = len(pairs)
    d = [int(c.correct) - int(b.correct) for b, c in pairs]
    mean = sum(d) / n
    if n > 1:
        sd = math.sqrt(sum((x - mean) ** 2 for x in d) / (n - 1))
        lower = mean - float(stats.t.ppf(rules.confidence, n - 1)) * sd / math.sqrt(n)
    else:
        lower = -math.inf  # one task proves nothing
    return AccuracyFloor(
        baseline=sum(b.correct for b, _ in pairs) / n,
        candidate=sum(c.correct for _, c in pairs) / n,
        difference=mean,
        lower_bound=lower,
        tolerance=rules.accuracy_tolerance,
        confidence=rules.confidence,
        n=n,
    )


def _mean(values: Sequence[float | None]) -> float | None:
    if not values or any(v is None for v in values):
        return None  # missing stays missing, never guessed
    return sum(v for v in values if v is not None) / len(values)


def objective_means(
    outcomes: Sequence[Outcome], one_time_bytes: int = 0, rules: Promotion | None = None
) -> dict[str, float | None]:
    """Mean per task of each objective; one-time bytes are amortized into wire bytes."""
    amortized = one_time_bytes / (rules or Promotion()).amortize_over_messages
    means: dict[str, float | None] = {
        k: _mean([getattr(o, k) for o in outcomes]) for k in OBJECTIVES
    }
    if means["wire_bytes"] is not None:
        means["wire_bytes"] += amortized
    return means


def pareto_front(points: dict[str, dict[str, float | None]]) -> dict[str, bool]:
    """Which named points no other point dominates (no worse everywhere, better
    somewhere), over the objectives every point measured. Smaller is better."""
    keys = [k for k in OBJECTIVES if all(p.get(k) is not None for p in points.values())]

    def dominates(a: dict[str, float | None], b: dict[str, float | None]) -> bool:
        pairs = [(a[k], b[k]) for k in keys]
        return all(x <= y for x, y in pairs) and any(x < y for x, y in pairs)  # type: ignore[operator]

    return {
        name: not any(dominates(other, p) for o, other in points.items() if o != name)
        for name, p in points.items()
    }


def judge(
    baseline: Sequence[Outcome],
    candidate: Sequence[Outcome],
    rules: Promotion,
    *,
    candidate_one_time_bytes: int = 0,
    baseline_one_time_bytes: int = 0,
) -> Verdict:
    floor = accuracy_floor(baseline, candidate, rules)
    base = objective_means(baseline, baseline_one_time_bytes, rules)
    cand = objective_means(candidate, candidate_one_time_bytes, rules)
    changes: dict[str, ObjectiveChange] = {k: ObjectiveChange(base[k], cand[k]) for k in OBJECTIVES}
    reasons: list[str] = []
    if not floor.passed:
        reasons.append(
            f"accuracy floor: lower bound {floor.lower_bound:.4f} of the paired difference "
            f"is below -{rules.accuracy_tolerance} at {rules.confidence:.0%} confidence"
        )
    total = sum(w for w in rules.weights.values() if w > 0)
    improvement = 0.0
    for objective, weight in rules.weights.items():
        if weight <= 0:
            continue
        rel = changes[objective].relative
        if rel is None:
            reasons.append(f"{objective} is weighted but was not measured")
            continue
        improvement += weight / total * rel
    if improvement <= rules.min_improvement:
        reasons.append(
            f"weighted improvement {improvement:.4f} does not exceed {rules.min_improvement}"
        )
    return Verdict(
        decision="reject" if reasons else "promote",
        reasons=reasons,
        accuracy=floor,
        objectives=changes,
        improvement=improvement,
        pareto=pareto_front({"baseline": base, "candidate": cand}),
    )


def _paired(
    baseline: Sequence[Outcome], candidate: Sequence[Outcome]
) -> list[tuple[Outcome, Outcome]]:
    b = {o.task_id: o for o in baseline}
    c = {o.task_id: o for o in candidate}
    if set(b) != set(c) or len(b) != len(baseline) or len(c) != len(candidate) or not b:
        raise ValueError("baseline and candidate must cover the same validation tasks once")
    return [(b[k], c[k]) for k in sorted(b)]
