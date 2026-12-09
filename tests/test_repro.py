"""Reproducibility metadata, and regenerating each task from it byte for byte."""

import hashlib
from pathlib import Path

import pytest

from ace.agents import FileMemoryStore
from ace.config import Arm, load_config
from ace.episode import run_episode
from ace.matched import entries_for, run_matched
from ace.repro import REQUIRED, regenerate_task, repro_metadata, task_inputs
from ace.store import FileStore
from ace.tasks.splits import build_splits, plan_for

EXAMPLES = Path(__file__).parent.parent / "examples"


async def test_single_episode_metadata_is_complete_and_regenerates(tmp_path: Path) -> None:
    config = load_config(EXAMPLES / "mock-episode.yaml")
    r = await run_episode(
        config,
        arm=Arm.A,
        seed=9,
        store=FileStore(tmp_path / "a"),
        memory=FileMemoryStore(tmp_path / "m"),
        experiment_id="exp",
    )
    repro = repro_metadata(config, r, split=None)
    assert set(REQUIRED) <= set(repro)
    assert repro["models"]["sender"]["requested_model"] == "mock-v1"
    assert repro["seeds"] == {
        "episode": 9,
        "task": 9,
        "model_calls": {"sender": [9], "receiver": [9]},
    }
    assert repro["hardware"]["model_server"] is None
    assert repro["task"]["generator_version"] == "referential-2"
    again = regenerate_task(repro)
    assert task_inputs(again) == task_inputs(r.task)
    assert hashlib.sha256(task_inputs(again)).hexdigest() == repro["task"]["inputs_sha256"]
    assert again.digest() == repro["task"]["digest"]


async def test_split_tasks_regenerate_byte_for_byte(tmp_path: Path) -> None:
    config = load_config(EXAMPLES / "mock-baselines.yaml")
    seen = []
    await run_matched(
        entries_for(config),
        store=FileStore(tmp_path / "a"),
        memory=FileMemoryStore(tmp_path / "m"),
        limit=4,
        on_episode=lambda e, t, r: seen.append((e, t, r)),
    )
    for entry, split_task, r in seen:
        repro = repro_metadata(
            entry.config, r, split=split_task.split, held_out=split_task.held_out
        )
        assert task_inputs(regenerate_task(repro)) == task_inputs(r.task)


def test_held_out_test_tasks_regenerate_too() -> None:
    config = load_config(EXAMPLES / "mock-baselines.yaml")
    splits = build_splits(plan_for(config.task))
    for st in splits.final_test._open():
        plan = plan_for(config.task)
        repro = {
            "task": {
                "id": st.task.id,
                "source": "splits",
                "split": "test",
                "plan": {
                    k: getattr(plan, k)
                    for k in (
                        "family",
                        "train",
                        "validation",
                        "test",
                        "seed",
                        "held_out_fraction",
                        "held_out_share_of_test",
                    )
                },
            }
        }
        assert task_inputs(regenerate_task(repro)) == task_inputs(st.task)


async def test_each_arm_and_variant_has_its_own_protocol_hash(tmp_path: Path) -> None:
    config = load_config(EXAMPLES / "mock-baselines.yaml")
    hashes = {}
    for entry in entries_for(config):
        r = await run_episode(
            entry.config,
            arm=entry.arm,
            seed=1,
            store=FileStore(tmp_path / "a"),
            memory=FileMemoryStore(tmp_path / "m"),
            experiment_id="x",
        )
        hashes[entry.label] = repro_metadata(entry.config, r, split=None)["protocol"]["hash"]
    assert len(set(hashes.values())) == len(hashes)


def test_an_unknown_task_cannot_be_regenerated() -> None:
    config = load_config(EXAMPLES / "mock-baselines.yaml")
    plan = plan_for(config.task)
    repro = {
        "task": {
            "id": "referential:nope",
            "source": "splits",
            "split": "train",
            "plan": plan.__dict__,
        }
    }
    with pytest.raises(LookupError):
        regenerate_task(repro)
