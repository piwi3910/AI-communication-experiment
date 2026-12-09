import asyncio
from pathlib import Path

import pytest

from ace.agents import FileMemoryStore
from ace.config import Arm, load_config
from ace.episode import run_episode
from ace.probes import Probe, corrupt, other_codec_id
from ace.store import FileStore

BASELINES = Path(__file__).parent.parent / "examples" / "mock-baselines.yaml"


def test_corruption_is_deterministic_and_flips_the_requested_share() -> None:
    data = bytes(range(100))
    a, b = corrupt(data, 0.05, "s:t"), corrupt(data, 0.05, "s:t")
    assert a == b and len(a) == len(data)
    assert sum(x != y for x, y in zip(a, data, strict=True)) == 5
    assert corrupt(data, 0.05, "other") != a
    assert sum(x != y for x, y in zip(corrupt(b"abc", 0.01, 1), b"abc", strict=True)) == 1


def test_probe_parsing_and_scope() -> None:
    assert Probe.parse("corrupt:0.1") == Probe("corrupt", 0.1)
    assert Probe.parse("version-mismatch").name == "version-mismatch"
    with pytest.raises(ValueError):
        Probe("corrupt", 0)
    with pytest.raises(ValueError):
        Probe.parse("shuffle")
    mismatch = Probe("version_mismatch")
    assert not mismatch.applies_to(Arm.A) and mismatch.applies_to(Arm.C)
    assert not Probe("corrupt", 0.1).applies_to(Arm.CONTROL)
    assert other_codec_id(2) == 3 and other_codec_id(3) == 2


def _episode(arm: Arm, probe: Probe | None, tmp: Path):  # type: ignore[no-untyped-def]
    return asyncio.run(
        run_episode(
            load_config(BASELINES),
            arm=arm,
            seed=1,
            store=FileStore(tmp / "a"),
            memory=FileMemoryStore(tmp / "m"),
            experiment_id="probe",
            probe=probe,
        )
    )


def test_a_probe_alters_only_what_reaches_the_receiver(tmp_path: Path) -> None:
    clean = _episode(Arm.A, None, tmp_path)
    probed = _episode(Arm.A, Probe("corrupt", 0.3), tmp_path)
    assert [m.wire_bytes for m in probed.messages] == [m.wire_bytes for m in clean.messages]
    assert probed.messages[0].text == clean.messages[0].text  # what was sent is unchanged
    assert probed.probe is not None and probed.probe["name"] == "corrupt-0.3"
    assert clean.probe is None


def test_a_mismatched_arm_c_receiver_cannot_read_the_frame(tmp_path: Path) -> None:
    r = _episode(Arm.C, Probe("version_mismatch"), tmp_path)
    assert r.probe is not None and r.probe["undecodable"] and r.probe["error"]
    with pytest.raises(ValueError, match="does not apply"):
        _episode(Arm.A, Probe("version_mismatch"), tmp_path)
