"""Arm D: textual shorthand with private notes that persist across one pair's rounds."""

import asyncio
from pathlib import Path

from ace.agents import FileMemoryStore
from ace.config import Arm, load_config
from ace.episode import run_episode
from ace.matched import ArmEntry, run_matched
from ace.models import ChatMessage, MockAdapter, ToolCall
from ace.store import FileStore

BASELINES = Path(__file__).parents[1] / "examples" / "mock-baselines.yaml"


def test_notes_persist_across_rounds_and_are_shown_in_the_prompt(tmp_path: Path) -> None:
    config = load_config(BASELINES)
    store, memory = FileStore(tmp_path / "a"), FileMemoryStore(tmp_path / "m")
    results = [
        asyncio.run(
            run_episode(config, arm=Arm.D, seed=s, store=store, memory=memory, experiment_id="pair")
        )
        for s in (1, 2, 3)
    ]
    assert all(r.success for r in results)
    assert memory.for_agent("pair", "sender").get("notes") == "rounds=3"
    assert memory.for_agent("pair", "receiver").get("notes") == "rounds=3"
    assert results[-1].notes_bytes == {"sender": 8, "receiver": 8}
    assert len(results[0].messages) == 1  # notes are not messages: never on the wire


def test_notes_are_capped_and_private_to_the_agent(tmp_path: Path) -> None:
    config = load_config(BASELINES)
    memory = FileMemoryStore(tmp_path / "m")
    sender = MockAdapter.scripted(
        [
            ChatMessage("assistant", None, (ToolCall("a", "update_notes", {"text": "x" * 5000}),)),
            ChatMessage("assistant", None, (ToolCall("b", "update_notes", {"text": "mine"}),)),
            ChatMessage("assistant", None, (ToolCall("c", "send_message", {"text": "hello"}),)),
        ]
    )
    receiver = MockAdapter.scripted(
        [ChatMessage("assistant", None, (ToolCall("r", "choose", {"id": "nope"}),))]
    )
    r = asyncio.run(
        run_episode(
            config,
            arm=Arm.D,
            seed=1,
            store=FileStore(tmp_path / "a"),
            memory=memory,
            experiment_id="pair",
            adapters={"sender": sender, "receiver": receiver},
        )
    )
    assert memory.for_agent("pair", "sender").get("notes") == "mine"
    assert memory.for_agent("pair", "receiver").get("notes") is None
    assert r.notes_bytes == {"sender": 4, "receiver": 0}
    assert "mine" not in str(r.receiver.final_message)  # type: ignore[union-attr]


def test_each_seed_is_a_fresh_pair_in_a_matched_run(tmp_path: Path) -> None:
    config = load_config(BASELINES)
    memory = FileMemoryStore(tmp_path / "m")
    result = asyncio.run(
        run_matched(
            [ArmEntry("A", Arm.A, config), ArmEntry("D", Arm.D, config)],
            store=FileStore(tmp_path / "a"),
            memory=memory,
            limit=3,
            experiment_id="x",
        )
    )
    per_seed = {o.seed for o in result.outcomes if o.label == "D"}
    assert per_seed == set(config.seeds)
    for seed in config.seeds:
        assert memory.for_agent(f"x-D-s{seed}", "sender").get("notes") == "rounds=3"
