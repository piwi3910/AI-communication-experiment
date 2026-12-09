import json
from pathlib import Path
from typing import Any

import pytest

from ace.agents import Agent, Budget, FileMemoryStore, StopReason, Tool
from ace.agents.runtime import ToolOutcome
from ace.models import ChatMessage, MockAdapter, ToolCall, ToolSpec

COUNT = ToolSpec("count", "increment a counter", {"type": "object", "properties": {}})
DONE = ToolSpec("done", "finish", {"type": "object", "properties": {}})


def counter_tool() -> Tool:
    state = {"n": 0}

    async def handler(_args: dict[str, object]) -> ToolOutcome:
        state["n"] += 1
        return ToolOutcome(json.dumps(state))

    return Tool(COUNT, handler)


async def _done(_args: dict[str, object]) -> ToolOutcome:
    return ToolOutcome("ok", end_turn=True)


def _call(name: str, i: int = 0) -> ChatMessage:
    return ChatMessage("assistant", None, (ToolCall(f"c{i}", name, {}),))


def _agent(name: str, adapter: MockAdapter, store: FileMemoryStore, **kw: object) -> Agent:
    return Agent(
        name=name,
        system_prompt=f"you are {name}",
        adapter=adapter,
        tools=[counter_tool(), Tool(DONE, _done)],
        memory=store.for_agent("exp-1", name),
        budget=kw.pop("budget", Budget(tokens=100_000, seconds=60)),  # type: ignore[arg-type]
        **kw,  # type: ignore[arg-type]
    )


async def test_two_agents_share_no_context_memory_or_tool_state(tmp_path: Path) -> None:
    store = FileMemoryStore(tmp_path)
    a = _agent(
        "sender", MockAdapter.scripted([_call("count", 1), _call("count", 2), _call("done")]), store
    )
    b = _agent("receiver", MockAdapter.scripted([_call("count", 1), _call("done")]), store)

    await a.run("sender's private observation: red circle")
    await b.run("receiver's view")

    assert a.context is not b.context
    assert not any("red circle" in (m.content or "") for m in b.context)
    # each agent's counter started from zero: tool state is per agent
    a_counts = [
        json.loads(m.content or "{}").get("n")
        for m in a.context
        if m.role == "tool" and m.content != "ok"
    ]
    b_counts = [
        json.loads(m.content or "{}").get("n")
        for m in b.context
        if m.role == "tool" and m.content != "ok"
    ]
    assert a_counts[:2] == [1, 2] and b_counts[0] == 1

    a.memory.set("plan", "say red")
    assert b.memory.get("plan") is None


async def test_token_budget_stops_the_agent_and_says_why(tmp_path: Path) -> None:
    adapter = MockAdapter.scripted([_call("count", i) for i in range(10)])
    agent = _agent("s", adapter, FileMemoryStore(tmp_path), budget=Budget(tokens=50, seconds=60))
    result = await agent.run("go " * 50)
    assert result.stop_reason == StopReason.TOKEN_BUDGET
    assert result.tokens_used > 50


async def test_time_budget_stops_the_agent_and_says_why(tmp_path: Path) -> None:
    ticks = iter(range(0, 1000, 10))
    adapter = MockAdapter.scripted([_call("count", i) for i in range(10)])
    agent = _agent(
        "s",
        adapter,
        FileMemoryStore(tmp_path),
        budget=Budget(tokens=10**9, seconds=25),
        clock=lambda: float(next(ticks)),
    )
    result = await agent.run("go")
    assert result.stop_reason == StopReason.TIME_BUDGET


async def test_a_tool_can_end_the_turn(tmp_path: Path) -> None:
    agent = _agent("s", MockAdapter.scripted([_call("done")]), FileMemoryStore(tmp_path))
    result = await agent.run("go")
    assert result.stop_reason == StopReason.ENDED_BY_TOOL


async def test_unknown_tools_and_tool_errors_go_back_to_the_model(tmp_path: Path) -> None:
    agent = _agent(
        "s",
        MockAdapter.scripted([_call("nope"), ChatMessage("assistant", "fine")]),
        FileMemoryStore(tmp_path),
    )
    result = await agent.run("go")
    assert result.stop_reason == StopReason.DONE
    assert "unknown tool" in (agent.context[3].content or "")


def test_memory_is_scoped_to_agent_and_experiment(tmp_path: Path) -> None:
    store = FileMemoryStore(tmp_path)
    store.for_agent("exp-1", "a").set("k", 1)
    assert store.for_agent("exp-1", "a").get("k") == 1  # persists across instances
    assert store.for_agent("exp-1", "b").get("k") is None
    assert store.for_agent("exp-2", "a").get("k") is None


def test_memory_scope_rejects_path_tricks(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        FileMemoryStore(tmp_path).for_agent("../x", "a")


async def test_no_tool_lets_an_agent_change_its_budget_or_scoring(tmp_path: Path) -> None:
    import dataclasses

    from ace import episode

    budget = Budget(tokens=100_000, seconds=60)
    agent = _agent(
        "rogue",
        MockAdapter.scripted(
            [
                ChatMessage("assistant", None, (ToolCall("a", "set_budget", {"tokens": 10**9}),)),
                ChatMessage("assistant", None, (ToolCall("b", "update_scoring", {"pass": True}),)),
                _call("done"),
            ]
        ),
        FileMemoryStore(tmp_path),
        budget=budget,
    )
    await agent.run("go")
    tool_turns = [m for m in agent.context if m.role == "tool"][:2]
    errors = [json.loads(m.content or "{}") for m in tool_turns]
    assert all("unknown tool" in e["error"] for e in errors)
    assert agent.budget == budget == Budget(tokens=100_000, seconds=60)
    with pytest.raises(dataclasses.FrozenInstanceError):
        agent.budget.tokens = 10**9  # type: ignore[misc]
    # every tool an episode can give an agent sends a message, records an action, or
    # writes the agent's own private notes (arm D)
    specs = [v for v in vars(episode).values() if isinstance(v, ToolSpec)]
    assert sorted(s.name for s in specs) == [
        "choose",
        "send_message",
        "send_payload",
        "submit_record",
        "update_notes",
    ]


async def test_a_failed_model_call_ends_the_turn_and_keeps_its_tokens(tmp_path: Path) -> None:
    from ace.agents.runtime import StopReason

    calls = {"n": 0}

    def flaky(messages: Any, tools: Any, seed: int) -> ChatMessage:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("upstream did not send headers within 120s")
        return ChatMessage("assistant", None, (ToolCall("a", "set_budget", {}),))

    agent = _agent("a", MockAdapter(flaky), FileMemoryStore(tmp_path))
    result = await agent.run("go")
    assert result.stop_reason is StopReason.MODEL_ERROR
    assert result.error == "RuntimeError: upstream did not send headers within 120s"
    assert result.tokens_used > 0  # the first call's tokens still count
