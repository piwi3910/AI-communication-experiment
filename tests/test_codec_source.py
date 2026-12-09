"""The reference codec natively (fast property and fuzz tests) and source validation."""

import random
from pathlib import Path
from typing import Any

import pytest

from ace.codecs import reference_codec as ref
from ace.codecs.validation import MAX_SOURCE_BYTES, validate_source
from ace.tasks import RecordGenerator, ReferentialGenerator

REFERENCE = Path(ref.__file__).read_text()


def _value(rng: random.Random, depth: int = 0) -> Any:
    kind = rng.randrange(8 if depth < 4 else 6)
    match kind:
        case 0:
            return rng.choice([None, True, False])
        case 1:
            return rng.randint(-(2**70), 2**70)
        case 2:
            return rng.choice([0.0, -0.0, 1.5, -2.25e-300, 1e308, rng.uniform(-1e9, 1e9)])
        case 3:
            return "".join(rng.choice("aé€😀\x00 z") for _ in range(rng.randrange(20)))
        case 4:
            return rng.randint(-5, 5)
        case 5:
            return ""
        case 6:
            return [_value(rng, depth + 1) for _ in range(rng.randrange(6))]
        case _:
            return _obj(rng, depth + 1)


def _obj(rng: random.Random, depth: int = 0) -> dict[str, Any]:
    return {
        f"{rng.choice('abcé')}{rng.randrange(99)}": _value(rng, depth)
        for _ in range(rng.randrange(7))
    }


def test_reference_round_trips_random_payloads() -> None:
    rng = random.Random("reference-codec")
    for _ in range(3000):
        p = _obj(rng)
        assert ref.decode(ref.encode(p)) == p


def test_reference_round_trips_task_payloads_and_is_smaller_than_json() -> None:
    import json

    for s in range(100):
        for p in (
            ReferentialGenerator().generate(s).sender_view,
            RecordGenerator().generate(s).answer,
        ):
            data = ref.encode(p)
            assert ref.decode(data) == p
            assert len(data) < len(json.dumps(p, separators=(",", ":")))


def test_reference_rejects_every_truncation_and_random_garbage() -> None:
    data = ref.encode(RecordGenerator().generate(1).answer)
    for cut in range(len(data)):
        with pytest.raises((ValueError, UnicodeDecodeError)):
            ref.decode(data[:cut])
    rng = random.Random("fuzz")
    for _ in range(20000):
        junk = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 24)))
        try:
            out = ref.decode(junk)
        except (ValueError, UnicodeDecodeError, RecursionError):
            continue
        assert isinstance(out, dict) and ref.encode(out) is not None


def test_the_reference_codec_passes_validation() -> None:
    assert validate_source(REFERENCE) == []


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("def encode(p): return b''\ndef decode(d): return {}\n", "abi"),
        ("ABI_VERSION = 1\ndef encode(p): return b''\n", "abi"),
        ("ABI_VERSION = 1\nSTATEFUL = True\ndef encode(p, s): ...\ndef decode(d, s): ...\n", "abi"),
        ("ABI_VERSION = 1\nimport os\n", "import"),
        ("ABI_VERSION = 1\nfrom socket import socket\n", "import"),
        ("ABI_VERSION = 1\nfrom . import x\n", "import"),
        ("ABI_VERSION = 1\nx = open('f')\n", "forbidden"),
        ("ABI_VERSION = 1\nx = eval('1')\n", "forbidden"),
        ("ABI_VERSION = 1\nx = ().__class__.__bases__\n", "forbidden"),
        ("ABI_VERSION = 1\nx = __builtins__\n", "forbidden"),
        ("ABI_VERSION = 1\ndef encode(p:\n", "syntax"),
        ("#" * (MAX_SOURCE_BYTES + 1), "too_large"),
    ],
)
def test_validation_rejects_with_a_reason(source: str, code: str) -> None:
    problems = validate_source(source)
    assert code in {p.code for p in problems}


def test_first_difference_points_at_the_field() -> None:
    from ace.codecs.runner import first_difference

    a = {"record": {"tracking": "AB", "insured": True, "n": [1, 2]}}
    assert first_difference(a, {"record": {"tracking": "AB", "n": [1, 2]}}) == (
        "payload.record.insured is missing after decode"
    )
    assert first_difference(a, {"record": {"tracking": "AB", "insured": True, "n": [1, 3]}}) == (
        "payload.record.n[1]: expected 2, decoded 3"
    )
    assert "appeared" in first_difference({}, {"x": 1})
