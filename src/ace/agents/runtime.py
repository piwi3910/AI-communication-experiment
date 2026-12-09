"""One agent: a role prompt, its own context, its own tools and a budget.

``Agent.run`` sends the conversation to the model, executes any tool calls with the
agent's own tool instances, feeds the results back, and repeats until the model
stops calling tools, a tool ends the turn, or a budget runs out. The result says
why it stopped. Nothing is shared between two ``Agent`` objects.
"""

import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ace.agents.memory import Memory
from ace.models.base import ChatMessage, Completion, ModelAdapter, ToolCall, ToolSpec


class StopReason(StrEnum):
    DONE = "done"  # the model replied without tool calls
    ENDED_BY_TOOL = "ended_by_tool"  # a tool declared the turn finished
    TOKEN_BUDGET = "token_budget"
    TIME_BUDGET = "time_budget"
    MAX_STEPS = "max_steps"
    MODEL_ERROR = "model_error"  # the model call failed after its retries


@dataclass(frozen=True)
class Budget:
    tokens: int
    seconds: float
    max_steps: int = 16


@dataclass
class ToolOutcome:
    content: str
    end_turn: bool = False


ToolHandler = Callable[[dict[str, Any]], Awaitable[ToolOutcome]]


@dataclass(frozen=True)
class Tool:
    spec: ToolSpec
    handler: ToolHandler


@dataclass
class AgentResult:
    stop_reason: StopReason
    final_message: ChatMessage | None
    completions: list[Completion] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens_used: int = 0
    seconds_used: float = 0.0
    error: str | None = None
    """Why the model call failed, when stop_reason is MODEL_ERROR (type and message,
    never request contents or keys)."""


def _tokens(c: Completion) -> int:
    u = c.usage
    return (u.input_tokens or 0) + (u.output_tokens or 0)


class Agent:
    def __init__(
        self,
        *,
        name: str,
        system_prompt: str,
        adapter: ModelAdapter,
        tools: list[Tool],
        memory: Memory,
        budget: Budget,
        seed: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.adapter = adapter
        self.memory = memory
        self.budget = budget
        self.seed = seed
        self._clock = clock
        self._tools = {t.spec.name: t for t in tools}
        self.context: list[ChatMessage] = [ChatMessage("system", system_prompt)]

    async def run(self, user_message: str) -> AgentResult:
        self.context.append(ChatMessage("user", user_message))
        result = AgentResult(stop_reason=StopReason.DONE, final_message=None)
        started = self._clock()
        specs = [t.spec for t in self._tools.values()]

        for _ in range(self.budget.max_steps):
            if result.tokens_used >= self.budget.tokens:
                return self._stop(result, StopReason.TOKEN_BUDGET, started)
            if self._clock() - started >= self.budget.seconds:
                return self._stop(result, StopReason.TIME_BUDGET, started)

            try:
                completion = await self.adapter.complete(list(self.context), specs, seed=self.seed)
            except Exception as e:  # recorded, so the turn's tokens so far stay counted
                result.error = f"{type(e).__name__}: {str(e)[:300]}"
                return self._stop(result, StopReason.MODEL_ERROR, started)
            result.completions.append(completion)
            result.tokens_used += _tokens(completion)
            reply = completion.message
            self.context.append(reply)
            result.final_message = reply

            if result.tokens_used > self.budget.tokens:
                return self._stop(result, StopReason.TOKEN_BUDGET, started)
            if not reply.tool_calls:
                return self._stop(result, StopReason.DONE, started)

            ended = False
            for call in reply.tool_calls:
                result.tool_calls.append(call)
                outcome = await self._call(call)
                self.context.append(ChatMessage("tool", outcome.content, tool_call_id=call.id))
                ended = ended or outcome.end_turn
            if ended:
                return self._stop(result, StopReason.ENDED_BY_TOOL, started)

        return self._stop(result, StopReason.MAX_STEPS, started)

    async def _call(self, call: ToolCall) -> ToolOutcome:
        tool = self._tools.get(call.name)
        if tool is None:
            return ToolOutcome(json.dumps({"error": f"unknown tool {call.name!r}"}))
        try:
            return await tool.handler(call.arguments)
        except Exception as e:  # a tool error goes back to the model, not up the stack
            return ToolOutcome(json.dumps({"error": f"{type(e).__name__}: {e}"}))

    def _stop(self, result: AgentResult, reason: StopReason, started: float) -> AgentResult:
        result.stop_reason = reason
        result.seconds_used = self._clock() - started
        return result
