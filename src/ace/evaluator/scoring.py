"""Scoring receiver actions against hidden answers. Only the evaluator calls this."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Score:
    success: bool
    accuracy: float
    fields: dict[str, bool]


def score_referential(answer: dict[str, Any], choice: str | None) -> Score:
    hit = choice is not None and choice == answer["id"]
    return Score(success=hit, accuracy=1.0 if hit else 0.0, fields={"id": hit})


def _same(expected: Any, got: Any) -> bool:
    # bool is an int subclass in Python: True must not count as 1, nor 1 as True
    return type(expected) is type(got) and expected == got


def score_record(answer: dict[str, Any], reconstruction: dict[str, Any] | None) -> Score:
    """Field by field: a field is right only if present with the same type and value.

    Missing fields are wrong; extra fields earn nothing. ``success`` means every
    field was reconstructed exactly (lossless); ``accuracy`` is the fraction right.
    """
    expected: dict[str, Any] = answer["record"]
    got = reconstruction or {}
    fields = {name: name in got and _same(value, got[name]) for name, value in expected.items()}
    right = sum(fields.values())
    return Score(success=right == len(fields), accuracy=right / len(fields), fields=fields)
