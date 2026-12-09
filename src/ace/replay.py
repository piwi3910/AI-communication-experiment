"""Replay an episode from its stored trace.

The trace holds both agents' contexts. Replaying feeds each agent its recorded
replies through a scripted adapter and runs the same episode code on the same task
views, so the channel, byte accounting and scoring are exercised again. A replay
that reproduces the messages and the action shows the stored trace is complete.
Token usage is not replayed: a scripted adapter reports estimates, not provider
counts.
"""

import json
from dataclasses import dataclass
from typing import Any

from ace.agents import FileMemoryStore
from ace.config import Arm, ExperimentConfig
from ace.episode import EpisodeResult, run_episode
from ace.models import ChatMessage, MockAdapter, ModelAdapter, ToolCall
from ace.store import ArtifactStore
from ace.tasks import Task


@dataclass(frozen=True)
class Replay:
    result: EpisodeResult
    messages_match: bool
    action_match: bool

    @property
    def faithful(self) -> bool:
        return self.messages_match and self.action_match


def _replies(context: list[dict[str, Any]]) -> list[ChatMessage]:
    return [
        ChatMessage(
            "assistant",
            m["content"],
            tuple(ToolCall(**tc) for tc in m.get("tool_calls") or ()),
        )
        for m in context
        if m["role"] == "assistant"
    ]


async def replay_episode(
    config: ExperimentConfig,
    trace_hash: str,
    *,
    store: ArtifactStore,
    memory: FileMemoryStore,
    answer: dict[str, Any],
) -> Replay:
    """Re-run the episode whose trace is ``trace_hash``. ``answer`` comes from the
    evaluator's answer store; the trace never contains it."""
    trace = json.loads(store.get(trace_hash))
    t = trace["task"]
    task = Task(
        id=t["id"],
        family=t["family"],
        generator_version=t["generator_version"],
        seed=t["seed"],
        sender_view=t["sender_view"],
        receiver_view=t["receiver_view"],
        answer=answer,
    )
    adapters: dict[str, ModelAdapter] = {
        "receiver": MockAdapter.scripted(_replies(trace["receiver_context"]))
    }
    if trace["sender_context"] is not None:
        adapters["sender"] = MockAdapter.scripted(_replies(trace["sender_context"]))
    result = await run_episode(
        config,
        arm=Arm(trace["arm"]),
        seed=trace["seed"],
        store=store,
        memory=memory,
        experiment_id=f"replay-{trace['episode_id']}",
        task=task,
        adapters=adapters,
    )
    recorded = [(m["text"], m["raw_bytes"], m["wire_bytes"]) for m in trace["messages"]]
    replayed = [(m.text, m.raw_bytes, m.wire_bytes) for m in result.messages]
    return Replay(result, recorded == replayed, result.action == trace["action"])
