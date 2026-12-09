"""Candidate scoring: the accuracy floor, separate objectives, and Pareto fronts."""

import math

import pytest
from pydantic import ValidationError

from ace.config import Promotion
from ace.evaluator.objectives import Outcome, accuracy_floor, judge, pareto_front


def run(correct: list[bool], wire: float, tokens: float | None = 0.0) -> list[Outcome]:
    return [
        Outcome(f"t{i}", c, wire, tokens=tokens, latency_seconds=0.1, cost=0.0)
        for i, c in enumerate(correct)
    ]


ALL = [True] * 200


def test_a_smaller_protocol_at_equal_accuracy_is_promoted() -> None:
    v = judge(run(ALL, 100), run(ALL, 60), Promotion())
    assert v.decision == "promote" and v.reasons == []
    assert v.objectives["wire_bytes"].relative == pytest.approx(0.4)
    assert v.pareto == {"baseline": False, "candidate": True}


def test_a_clear_accuracy_regression_is_rejected_whatever_it_saves() -> None:
    worse = [i % 10 != 0 for i in range(200)]  # 90% against 100%
    v = judge(run(ALL, 100), run(worse, 10), Promotion())
    assert v.decision == "reject" and "accuracy floor" in v.reasons[0]
    assert v.accuracy.difference == pytest.approx(-0.1)


def test_the_floor_uses_a_confidence_bound_not_the_point_estimate() -> None:
    # one miss in 200: the point estimate (-0.005) is within a 1% tolerance, but the
    # 95% lower bound is not; a looser tolerance lets it through.
    one_miss = [i != 0 for i in range(200)]
    tight = accuracy_floor(run(ALL, 1), run(one_miss, 1), Promotion())
    assert tight.difference > -0.01 and not tight.passed
    loose = accuracy_floor(run(ALL, 1), run(one_miss, 1), Promotion(accuracy_tolerance=0.02))
    assert loose.passed
    assert not accuracy_floor(run([True], 1), run([True], 1), Promotion()).passed  # n = 1


def test_weights_and_thresholds_come_from_the_config() -> None:
    v = judge(run(ALL, 100), run(ALL, 95), Promotion(min_improvement=0.1))
    assert v.decision == "reject" and "weighted improvement" in v.reasons[0]
    tokens_only = Promotion(weights={"tokens": 1.0})
    v = judge(run(ALL, 100, tokens=50), run(ALL, 10, tokens=60), tokens_only)
    assert v.decision == "reject"  # fewer bytes but more tokens, and only tokens count
    assert v.objectives["wire_bytes"].relative == pytest.approx(0.9)  # still reported
    with pytest.raises(ValidationError):
        Promotion(weights={"wire_bytes": 0.0})


def test_an_unmeasured_weighted_objective_is_missing_not_zero() -> None:
    v = judge(run(ALL, 100, None), run(ALL, 50, None), Promotion(weights={"tokens": 1.0}))
    assert v.objectives["tokens"].baseline is None and v.decision == "reject"
    assert "not measured" in v.reasons[0]


def test_one_time_bytes_are_amortized_into_wire_bytes() -> None:
    rules = Promotion(amortize_over_messages=10)
    v = judge(run(ALL, 100), run(ALL, 60), rules, candidate_one_time_bytes=500)
    assert v.objectives["wire_bytes"].candidate == pytest.approx(110)
    assert v.decision == "reject"  # the dictionary and negotiation cost outweigh the saving


def test_pareto_front_keeps_every_tradeoff() -> None:
    front = pareto_front(
        {
            "a": {"wire_bytes": 10, "tokens": 100},
            "b": {"wire_bytes": 50, "tokens": 20},
            "c": {"wire_bytes": 60, "tokens": 120},
        }
    )
    assert front == {"a": True, "b": True, "c": False}


def test_tasks_must_pair_exactly() -> None:
    with pytest.raises(ValueError, match="same validation tasks"):
        judge(run(ALL, 1), run(ALL[:-1], 1), Promotion())
    assert math.isinf(accuracy_floor(run([True], 1), run([False], 1), Promotion()).lower_bound)


def test_details_are_json_safe_even_with_infinite_bounds() -> None:
    import json

    v = judge(run([True], 0), run([True], 5), Promotion())
    details = v.details()
    json.dumps(details, allow_nan=False)
    assert details["accuracy"]["lower_bound"] == "-inf"
    assert details["objectives"]["wire_bytes"]["relative"] == "-inf"
