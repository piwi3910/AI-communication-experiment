"""Baseline arms with the deterministic mock model."""

import json
from pathlib import Path
from typing import Any

import pytest

from ace.agents import FileMemoryStore
from ace.config import Arm, ExperimentConfig, load_config, parse_config
from ace.episode import EpisodeResult, run_episode
from ace.replay import replay_episode
from ace.store import FileStore
from ace.tasks import Task
from ace.tasks.record import SHIPMENT
from ace.tasks.splits import SplitPlan, build_splits

MOCK = Path(__file__).parent.parent / "examples" / "mock-episode.yaml"


def config(**changes: Any) -> ExperimentConfig:
    data = load_config(MOCK).resolved()
    for path, value in changes.items():
        *parents, leaf = path.split("__")
        node = data
        for p in parents:
            node = node[p]
        node[leaf] = value
    return parse_config(data)


async def episode(
    tmp: Path, cfg: ExperimentConfig, arm: Arm, seed: int = 1, task: Task | None = None
) -> EpisodeResult:
    return await run_episode(
        cfg,
        arm=arm,
        seed=seed,
        store=FileStore(tmp / "artifacts"),
        memory=FileMemoryStore(tmp / "memory"),
        experiment_id="exp",
        task=task,
    )


def _tolerance(p: float, n: int) -> float:
    return 4 * (p * (1 - p) / n) ** 0.5 + 1e-9


# --- control


async def test_control_runs_no_sender_and_sends_nothing(tmp_path: Path) -> None:
    r = await episode(tmp_path, config(), Arm.CONTROL)
    assert r.sender is None and r.messages == [] and "sender" not in r.agent_models
    trace = json.loads(FileStore(tmp_path / "artifacts").get(r.trace_hash))
    assert json.loads(trace["receiver_context"][1]["content"])["message"] is None


async def test_control_accuracy_matches_chance_for_referential_games(tmp_path: Path) -> None:
    n = 400
    results = [await episode(tmp_path, config(), Arm.CONTROL, seed=s) for s in range(n)]
    accuracy = sum(r.success for r in results) / n
    assert abs(accuracy - 0.25) < _tolerance(0.25, n)


async def test_control_accuracy_matches_chance_for_records(tmp_path: Path) -> None:
    n = 300
    cfg = config(task__family="record")
    results = [await episode(tmp_path, cfg, Arm.CONTROL, seed=s) for s in range(n)]
    per_field = {
        "int": lambda f: 1 / (f.high - f.low + 1),
        "enum": lambda f: 1 / len(f.values),
        "bool": lambda f: 0.5,
        "code": lambda f: 32.0**-f.length,
    }
    chance = sum(per_field[f.kind](f) for f in SHIPMENT.fields) / len(SHIPMENT.fields)
    accuracy = sum(r.score.accuracy for r in results) / n
    assert abs(accuracy - chance) < 0.03  # mean of 8 per-field rates over 300 episodes


# --- arm A


async def test_arm_a_runs_on_the_shared_task_set_with_bytes_and_tokens(tmp_path: Path) -> None:
    splits = build_splits(SplitPlan("referential", train=20, validation=5, test=5, seed=3))
    for t in splits.train:
        r = await episode(tmp_path, config(), Arm.A, task=t.task)
        (m,) = r.messages
        assert m.raw_bytes > 0 and m.wire_bytes == m.raw_bytes + m.framing_bytes
        assert r.sender is not None and r.sender.completions
        assert all(c.usage.output_tokens is not None for c in r.sender.completions)
        assert r.success


@pytest.mark.parametrize("family", ["referential", "record"])
@pytest.mark.parametrize("arm", [Arm.CONTROL, Arm.A, Arm.B, Arm.C])
async def test_episodes_replay_from_their_stored_traces(
    tmp_path: Path, family: str, arm: Arm
) -> None:
    cfg = config(task__family=family, arm_settings__B__over_budget="truncate")
    original = await episode(tmp_path, cfg, arm, seed=5)
    replay = await replay_episode(
        cfg,
        original.trace_hash,
        store=FileStore(tmp_path / "artifacts"),
        memory=FileMemoryStore(tmp_path / "replay-memory"),
        answer=original.task.answer,
    )
    assert replay.faithful
    assert replay.result.score == original.score


# --- arm B


async def test_arm_b_rejects_over_budget_messages_and_records_it(tmp_path: Path) -> None:
    cfg = config(task__family="record")  # a record does not fit in 48 bytes
    r = await episode(tmp_path, cfg, Arm.B)
    assert r.messages == []
    assert [x.attempt for x in r.rejected] == [1, 2, 3]
    assert all(x.raw_bytes > 48 for x in r.rejected)
    assert r.score.accuracy < 1


async def test_arm_b_truncates_when_configured(tmp_path: Path) -> None:
    cfg = config(
        task__family="record", arm_settings__B__over_budget="truncate", arm_settings__B__limit=40
    )
    r = await episode(tmp_path, cfg, Arm.B)
    (m,) = r.messages
    assert m.outcome == "truncated" and m.raw_bytes <= 40 and r.rejected == []


async def test_arm_b_delivers_messages_within_budget(tmp_path: Path) -> None:
    r = await episode(tmp_path, config(), Arm.B)
    (m,) = r.messages
    assert m.outcome == "delivered" and m.raw_bytes <= 48 and r.success


async def test_arm_b_token_budgets_are_estimates(tmp_path: Path) -> None:
    cfg = config(arm_settings__B__unit="tokens", arm_settings__B__limit=3)
    r = await episode(tmp_path, cfg, Arm.B)
    assert (r.rejected and "tokens" not in r.rejected[0].reason) or r.rejected[0].reason


def test_the_budget_is_part_of_the_config_hash() -> None:
    base = config()
    assert base.config_hash() != config(arm_settings__B__limit=64).config_hash()
    assert base.config_hash() != config(arm_settings__B__over_budget="truncate").config_hash()


# --- arm C


@pytest.mark.parametrize("family", ["referential", "record"])
@pytest.mark.parametrize("codec", ["json", "msgpack", "cbor"])
@pytest.mark.parametrize("compression", ["none", "zstd"])
async def test_arm_c_delivers_the_payload_through_the_codec(
    tmp_path: Path, family: str, codec: str, compression: str
) -> None:
    cfg = config(
        task__family=family,
        arm_settings__C__codec=codec,
        arm_settings__C__compression=compression,
    )
    r = await episode(tmp_path, cfg, Arm.C, seed=2)
    (m,) = r.messages
    assert r.success
    assert m.codec == (f"{codec}+zstd" if compression == "zstd" else codec)
    frame = FileStore(tmp_path / "artifacts").get(m.payload_hash)
    assert len(frame) == m.wire_bytes and m.framing_bytes >= 4
