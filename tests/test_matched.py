from pathlib import Path
from typing import Any

import pytest

from ace.agents import FileMemoryStore
from ace.config import Arm, ExperimentConfig, load_config, parse_config
from ace.matched import ArmEntry, MismatchError, check_matched, entries_for, run_matched
from ace.store import FileStore

BASELINES = Path(__file__).parent.parent / "examples" / "mock-baselines.yaml"


def config(**changes: Any) -> ExperimentConfig:
    data = load_config(BASELINES).resolved()
    for path, value in changes.items():
        *parents, leaf = path.split("__")
        node = data
        for p in parents:
            node = node[p]
        node[leaf] = value
    return parse_config(data)


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"seeds": [1, 3]}, "seeds"),
        ({"task__split_seed": 2}, "task"),
        ({"task__family": "record"}, "task"),
        ({"budgets__tokens": 999}, "budgets"),
        ({"models__mock__model": "mock-v2"}, "models"),
    ],
)
def test_a_matched_run_refuses_arms_that_differ(change: dict[str, Any], field: str) -> None:
    entries = [ArmEntry("A", Arm.A, config()), ArmEntry("B", Arm.B, config(**change))]
    with pytest.raises(MismatchError, match=field):
        check_matched(entries)


def test_an_arm_may_differ_in_its_own_settings() -> None:
    check_matched(entries_for(config()))  # includes C with and without zstd


def test_protocol_less_codec_arms_and_repeated_labels_are_refused() -> None:
    with pytest.raises(MismatchError, match="need a protocol"):
        check_matched([ArmEntry("G", Arm.G, config())])
    with pytest.raises(MismatchError, match="repeat"):
        check_matched([ArmEntry("A", Arm.A, config()), ArmEntry("A", Arm.A, config())])


def test_arm_c_runs_with_and_without_compression() -> None:
    assert [e.label for e in entries_for(config())] == [
        "control",
        "A",
        "B",
        "C:msgpack",
        "C:msgpack+zstd",
    ]


async def _run(tmp: Path, **kw: Any):  # type: ignore[no-untyped-def]
    return await run_matched(
        entries_for(config()),
        store=FileStore(tmp / "a"),
        memory=FileMemoryStore(tmp / "m"),
        **kw,
    )


async def test_results_are_paired_per_task_and_seed(tmp_path: Path) -> None:
    result = await _run(tmp_path, limit=6)
    pairs = result.paired()
    assert len(pairs) == 6 * 2  # six tasks, two seeds
    assert {s for _, s in pairs} == {1, 2}
    for by_arm in pairs.values():
        assert set(by_arm) == set(result.labels)


async def test_the_report_puts_control_accuracy_next_to_every_arm(tmp_path: Path) -> None:
    result = await _run(tmp_path, limit=6)
    rows = {r["arm"]: r for r in result.report()}
    control = rows["control"]["accuracy"]
    assert all(r["control_accuracy"] == control for r in rows.values())
    assert rows["A"]["accuracy"] == 1.0
    assert rows["B"]["vs"]["reference"] == "A" and rows["B"]["vs"]["pairs"] == 12
    assert rows["control"]["vs"]["wire_bytes_ratio"] == 0


async def test_the_final_test_split_is_never_run(tmp_path: Path) -> None:
    with pytest.raises(MismatchError, match="evaluator"):
        await _run(tmp_path, split="test")
