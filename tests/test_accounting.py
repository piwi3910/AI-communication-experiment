"""Byte accounting: golden fixtures, framing in wire totals, amortized one-time costs."""

import json
from pathlib import Path

import pytest

from ace.accounting import EMPTY, ByteLedger, ledger
from ace.agents import FileMemoryStore
from ace.codecs.fixed import FixedCodec, header_bytes
from ace.config import Arm, load_config, parse_config
from ace.episode import SentMessage, envelope, run_episode
from ace.store import FileStore

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "byte_counts.json").read_text())
MOCK = Path(__file__).parent.parent / "examples" / "mock-episode.yaml"


@pytest.mark.parametrize("name", sorted(FIXTURES["envelope_v1"]))
def test_text_envelope_matches_golden_fixtures(name: str) -> None:
    f = FIXTURES["envelope_v1"][name]
    wire = envelope(f["text"], 0)
    raw = len(f["text"].encode())
    assert (raw, len(wire) - raw, len(wire)) == (f["raw"], f["framing"], f["wire"])


@pytest.mark.parametrize("payload", sorted(FIXTURES["fixed_codecs"]))
@pytest.mark.parametrize("codec", ["json", "msgpack", "cbor"])
@pytest.mark.parametrize("zstd", [False, True])
def test_fixed_codecs_match_golden_fixtures(payload: str, codec: str, zstd: bool) -> None:
    entry = FIXTURES["fixed_codecs"][payload]
    c = FixedCodec(codec, zstd)  # type: ignore[arg-type]
    frame = c.encode(entry["payload"])
    assert {"framing": header_bytes(frame), "wire": len(frame)} == entry[c.name]


@pytest.mark.parametrize("arm", [Arm.A, Arm.B, Arm.C])
async def test_wire_totals_include_the_framing(tmp_path: Path, arm: Arm) -> None:
    """Computed independently of the episode code: drop framing anywhere and this fails."""
    data = load_config(MOCK).resolved()
    data["arm_settings"]["C"]["compression"] = "none"
    config = parse_config(data)
    r = await run_episode(
        config,
        arm=arm,
        seed=4,
        store=FileStore(tmp_path / "a"),
        memory=FileMemoryStore(tmp_path / "m"),
        experiment_id="exp",
    )
    (m,) = r.messages
    if arm is Arm.C:
        expected = FixedCodec("msgpack", zstd=False).encode(json.loads(m.text))
    else:
        expected = envelope(m.text, 0)
    assert m.wire_bytes == len(expected)
    assert m.framing_bytes > 0
    book = ledger(r.messages)
    assert book.wire == len(expected) == book.framing + book.body
    assert book.amortized_total == len(expected)


def test_one_time_costs_are_counted_in_amortized_totals() -> None:
    msgs = [SentMessage(i, "x", "h", 10, 15, 5) for i in range(10)]
    book = ledger(msgs, dictionary=300, setup=120, negotiation=80)
    assert book.wire == 150
    assert book.amortized_total == 150 + 500
    assert book.per_message() == pytest.approx(65.0)
    assert (book + book).amortized_total == 2 * book.amortized_total


def test_framing_must_be_inside_wire_bytes() -> None:
    with pytest.raises(ValueError, match="framing"):
        ledger([SentMessage(0, "x", "h", 10, 4, 5)])
    with pytest.raises(ValueError, match="negative"):
        ByteLedger(1, 1, 1, 1, setup=-1)


def test_nothing_sent_costs_nothing() -> None:
    assert ledger([]) == EMPTY and EMPTY.per_message() is None
