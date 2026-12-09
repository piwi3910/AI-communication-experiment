"""Arms E and F: episodes that communicate through an agent codec in the sandbox."""

import asyncio
from pathlib import Path

import pytest

from ace.agents import FileMemoryStore
from ace.codecs import reference_codec
from ace.codecs.runner import CodecRunner, canonical
from ace.codecs.session import Protocol, ProtocolSession
from ace.config import Arm, load_config, parse_config
from ace.episode import run_episode
from ace.matched import ArmEntry, MismatchError, check_matched, run_matched
from ace.registry import version_hash
from ace.sandbox import SandboxPool
from ace.scripted.codecs import INTERNING
from ace.store import FileStore

BASELINES = Path(__file__).parents[2] / "examples" / "mock-baselines.yaml"
REFERENCE = Path(reference_codec.__file__).read_text()


def proto(source: str) -> Protocol:
    return Protocol(version_hash(source, {}, None), source)


def config():  # type: ignore[no-untyped-def]
    data = load_config(BASELINES).resolved()
    data["arms"] = ["A", "E", "F"]
    return parse_config(data)


def test_e_and_f_run_on_the_shared_matched_tasks(pool: SandboxPool, tmp_path: Path) -> None:
    cfg = config()
    entries = [
        ArmEntry("A", Arm.A, cfg),
        ArmEntry("E", Arm.E, cfg, proto(REFERENCE)),
        ArmEntry("F", Arm.F, cfg, proto(INTERNING)),
    ]
    result = asyncio.run(
        run_matched(
            entries,
            store=FileStore(tmp_path / "a"),
            memory=FileMemoryStore(tmp_path / "m"),
            limit=4,
            runner=CodecRunner(pool),
        )
    )
    pairs = result.paired()
    assert len(pairs) == 4 * len(cfg.seeds) and all(len(v) == 3 for v in pairs.values())
    by = {lab: [o for o in result.outcomes if o.label == lab] for lab in ("A", "E", "F")}
    assert all(o.success for o in by["E"] + by["F"])
    # F pays its preset dictionary once per seed, on that seed's first episode
    dictionary = len(canonical(reference_like_initial_state()))
    for seed in cfg.seeds:
        f = [o for o in by["F"] if o.seed == seed]
        assert f[0].amortized_bytes - f[0].wire_bytes == dictionary
        assert all(o.amortized_bytes == o.wire_bytes for o in f[1:])
    assert sum(o.wire_bytes for o in by["F"]) < sum(o.wire_bytes for o in by["E"])


def reference_like_initial_state() -> list[str]:
    ns: dict[str, object] = {}
    exec(INTERNING, ns)
    return ns["initial_state"]()  # type: ignore[operator, no-any-return]


def test_a_stateful_session_keeps_both_sides_in_step(pool: SandboxPool) -> None:
    session = ProtocolSession(proto(INTERNING), CodecRunner(pool))
    first = session.send({"color": "magenta", "shape": "circle"})
    again = session.send({"color": "magenta", "shape": "circle"})
    assert first.decoded == again.decoded == {"color": "magenta", "shape": "circle"}
    assert first.dictionary_bytes > 0 and again.dictionary_bytes == 0
    assert len(again.wire) < len(first.wire)  # "magenta" became a one-byte reference


def test_diverging_states_fail_the_message(pool: SandboxPool, tmp_path: Path) -> None:
    lopsided = INTERNING.replace("    return out, table\n", "    return out, table + ['x']\n")
    session = ProtocolSession(proto(lopsided), CodecRunner(pool))
    cfg = config()
    r = asyncio.run(
        run_episode(
            cfg,
            arm=Arm.F,
            seed=1,
            store=FileStore(tmp_path / "a"),
            memory=FileMemoryStore(tmp_path / "m"),
            experiment_id="x",
            session=session,
        )
    )
    assert r.messages == [] and not r.success
    # each failed encode is a counted, explained rejected send, at most three
    assert 1 <= len(r.rejected) <= 3
    assert all(x.reason.startswith("E_ROUNDTRIP: ") for x in r.rejected)


def test_the_sender_is_told_the_protocol_payload_schema() -> None:
    from ace.episode import sender_prompt

    for family, key in (("record", "record"), ("referential", "target")):
        for arm in (Arm.E, Arm.F):
            prompt = sender_prompt(arm, family, config())
            assert f'{{"{key}": <object>}}' in prompt and "unchanged" in prompt


def test_arms_need_the_right_protocol() -> None:
    cfg = config()
    with pytest.raises(MismatchError, match="need a protocol"):
        check_matched([ArmEntry("E", Arm.E, cfg)])
    with pytest.raises(MismatchError, match="stateless"):
        check_matched([ArmEntry("E", Arm.E, cfg, proto(INTERNING))])
    with pytest.raises(MismatchError, match="need a protocol"):
        check_matched([ArmEntry("A", Arm.A, cfg, proto(REFERENCE))])
