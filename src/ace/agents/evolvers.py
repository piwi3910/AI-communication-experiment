"""LLM agents that evolve a protocol through the agent tools (arms E and F).

``LLMProposer`` writes codec source: each generation it sees the active protocol,
released aggregate feedback and what became of its earlier candidates, then may
propose, test (on public payloads), and request promotion. ``LLMPeer`` reviews
the proposer's new candidates (inspect, test) and accepts or rejects each in
negotiation; a rejection blocks promotion, and negotiation bytes are counted.

Both act only through ``AgentTools`` under the agent database role. They see
public payloads (sender views of training tasks, which an agent sees anyway),
never answers, scores or evaluation details. The loop tells the peer which
candidates are new, as a platform notification; nothing else passes between
the two agents outside the tools.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel

from ace.agents.memory import Memory
from ace.agents.runtime import Agent, Budget, Tool, ToolOutcome
from ace.mcp.tools import MAX_PUBLIC_CASES, AgentTools, Feedback, ToolError
from ace.models.base import ModelAdapter, ToolSpec
from ace.sandbox import ALLOWED_IMPORTS, FORBIDDEN_BUILTINS

ABI_STATELESS = """\
A codec is one Python file (at most 64 KiB) defining at top level:
  ABI_VERSION = 1
  def encode(payload: dict) -> bytes
  def decode(data: bytes) -> dict
decode(encode(p)) must equal p exactly (lossless), and encode must be deterministic."""

ABI_STATEFUL = """\
A codec is one Python file (at most 64 KiB) defining at top level:
  ABI_VERSION = 1
  STATEFUL = True                      (optional; a stateless codec is also allowed)
  def initial_state() -> JSON value    (a shared dictionary both sides start from)
  def encode(payload: dict, state) -> (bytes, new_state)
  def decode(data: bytes, state) -> (dict, new_state)
Sender and receiver each hold the state; after every message their new states must
be equal. State persists across one sender-receiver pair's messages. The initial
state's JSON size is counted once as dictionary bytes, so a big dictionary must
earn its keep. State is at most 64 KiB of JSON. decode(encode(p)) must equal p."""

RULES = f"""\
Rules the sandbox enforces: only these imports: {", ".join(ALLOWED_IMPORTS)} (no zlib,
lzma or bz2: write your own scheme). Forbidden: {", ".join(FORBIDDEN_BUILTINS)}, any
dunder name or attribute, time and randomness. Messages at most 16 KiB. Invalid
source is quarantined and never runs. Malformed input must make decode raise."""


def _tool(spec: ToolSpec, fn: Callable[[dict[str, Any]], Any]) -> Tool:
    async def handler(args: dict[str, Any]) -> ToolOutcome:
        try:
            out = fn(args)
        except ToolError as e:
            return ToolOutcome(json.dumps({"error": f"{e.code}: {e.message}"}))
        if isinstance(out, BaseModel):
            return ToolOutcome(out.model_dump_json(by_alias=True))
        return ToolOutcome(json.dumps(out))

    return Tool(spec, handler)


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required}


INSPECT = ToolSpec(
    "inspect_protocol",
    "Source, schema, status and lineage of a protocol version.",
    _obj({"version": {"type": "string"}}, ["version"]),
)
PROPOSE = ToolSpec(
    "propose_protocol",
    "Register a new candidate codec (immutable). parent_version is the version it "
    "improves on, or null.",
    _obj(
        {
            "parent_version": {"type": ["string", "null"]},
            "source": {"type": "string"},
            "rationale": {"type": "string"},
        },
        ["source", "rationale"],
    ),
)
TEST = ToolSpec(
    "test_protocol",
    "Round-trip public payloads through a candidate in the sandbox; omit public_cases "
    "to use the sample payloads. Reports per-case sizes and errors.",
    _obj(
        {"candidate": {"type": "string"}, "public_cases": {"type": "array", "items": {}}},
        ["candidate"],
    ),
)
REQUEST = ToolSpec(
    "request_promotion",
    "Ask for independent evaluation of a candidate that passed your tests. At most one per round.",
    _obj({"candidate": {"type": "string"}}, ["candidate"]),
)
NEGOTIATE = ToolSpec(
    "negotiate_protocol",
    "Accept or reject the proposer's candidate. A rejection blocks its promotion.",
    _obj(
        {
            "candidate": {"type": "string"},
            "decision": {"type": "string", "enum": ["accept", "reject"]},
            "note": {"type": "string"},
        },
        ["candidate", "decision"],
    ),
)


def _final(result: Any) -> str:
    """The agent's last words (for diagnosing a round that did nothing)."""
    msg = result.final_message
    return (msg.content or "")[:400] if msg is not None else ""


class _Loop:
    """One event loop for an agent's whole life. A model client's connections are
    bound to the loop they were opened in, so a fresh ``asyncio.run`` per round
    breaks the second round with "Event loop is closed"."""

    def __init__(self) -> None:
        self.runner = asyncio.Runner()

    def run(self, coro: Awaitable[Any]) -> Any:
        return self.runner.run(coro)  # type: ignore[arg-type]

    def close(self) -> None:
        self.runner.close()


@dataclass
class Review:
    """Platform notification to the peer: candidates the proposer registered."""

    pending: list[str] = field(default_factory=list)


Run = Callable[[Agent, str], Awaitable[Any]]


@dataclass
class LLMProposer:
    adapter: ModelAdapter
    memory: Memory
    arm: Literal["E", "F"]
    schema: dict[str, Any]
    samples: list[dict[str, Any]]
    review: Review
    budget: Budget = field(default_factory=lambda: Budget(tokens=60_000, seconds=900, max_steps=14))
    seed: int = 0
    tokens_used: int = 0
    candidates: list[str] = field(default_factory=list)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    loop: _Loop = field(default_factory=lambda: _Loop())

    def _run(self, coro: Awaitable[Any]) -> Any:
        return self.loop.run(coro)

    def _cases(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        cases = args.get("public_cases") or self.samples
        return [c for c in cases if isinstance(c, dict)][:MAX_PUBLIC_CASES]

    def act(self, generation: int, tools: AgentTools, feedback: Feedback) -> None:
        proposed: list[str] = []

        def propose(a: dict[str, Any]) -> Any:
            r = tools.propose_protocol(
                a.get("parent_version"), str(a["source"]), self.schema, str(a["rationale"])
            )
            if r.created:
                proposed.append(r.version)
                self.candidates.append(r.version)
            return r

        requested: list[str] = []

        def request(a: dict[str, Any]) -> Any:
            if requested:
                return {"error": "one promotion request per round"}
            requested.append(str(a["candidate"]))
            return tools.request_promotion(str(a["candidate"]))

        agent = Agent(
            name="proposer",
            system_prompt=self._system(),
            adapter=self.adapter,
            tools=[
                _tool(INSPECT, lambda a: tools.inspect_protocol(str(a["version"]))),
                _tool(PROPOSE, propose),
                _tool(TEST, lambda a: tools.test_protocol(str(a["candidate"]), self._cases(a))),
                _tool(REQUEST, request),
            ],
            memory=self.memory,
            budget=self.budget,
            seed=self.seed + generation,
        )
        result = self._run(agent.run(self._brief(generation, tools, feedback)))
        self.tokens_used += result.tokens_used
        self.review.pending.extend(proposed)
        self.transcript.append(
            {
                "generation": generation,
                "stop": str(result.stop_reason),
                "tokens": result.tokens_used,
                "tool_calls": [c.name for c in result.tool_calls],
                "final": _final(result),
                "error": result.error,
                "proposed": proposed,
                "requested": requested,
            }
        )

    def _system(self) -> str:
        abi = ABI_STATEFUL if self.arm == "F" else ABI_STATELESS
        return (
            "You design a binary communication protocol for a sender and receiver agent. "
            "Each message carries one JSON payload like the samples below. Every byte on "
            "the wire is counted; accuracy must not drop, so the codec must be lossless. "
            "Each round you may propose a better codec, test it, fix it, and request "
            "promotion of one passing candidate. An independent evaluator decides; you "
            "cannot activate anything yourself. Work only through tool calls: a reply "
            "without a tool call ends your round. When a test fails, read each case's "
            "error and message, then propose a fixed version with the failing one as "
            "parent_version.\n\n"
            f"{abi}\n\n{RULES}"
        )

    def _brief(self, generation: int, tools: AgentTools, feedback: Feedback) -> str:
        statuses = {}
        for v in self.candidates[-6:]:
            try:
                statuses[v] = tools.inspect_protocol(v).status
            except ToolError:
                continue
        active = None
        for v in reversed(self.candidates):
            try:
                if tools.inspect_protocol(v).active:
                    active = v
                    break
            except ToolError:
                continue
        current = (
            {"version": active, "source": tools.inspect_protocol(active).source}
            if active
            else "none yet: the baseline is a generic tagged-binary JSON codec"
        )
        return json.dumps(
            {
                "round": generation,
                "active_protocol": current,
                "your_recent_candidates": statuses,
                "feedback": [i.aggregates for i in feedback.items[-3:]],
                "payload_samples": self.samples[:3],
            },
            indent=1,
        )


@dataclass
class LLMPeer:
    adapter: ModelAdapter
    memory: Memory
    proposer_id: str
    samples: list[dict[str, Any]]
    review: Review
    budget: Budget = field(default_factory=lambda: Budget(tokens=30_000, seconds=600, max_steps=10))
    seed: int = 0
    tokens_used: int = 0
    transcript: list[dict[str, Any]] = field(default_factory=list)
    loop: _Loop = field(default_factory=lambda: _Loop())

    def _run(self, coro: Awaitable[Any]) -> Any:
        return self.loop.run(coro)

    def act(self, generation: int, tools: AgentTools, feedback: Feedback) -> None:
        if not self.review.pending:
            return
        pending, self.review.pending = list(self.review.pending), []
        decided: dict[str, str] = {}

        def negotiate(a: dict[str, Any]) -> Any:
            cand = str(a["candidate"])
            decision: Literal["accept", "reject"] = (
                "accept" if a.get("decision") == "accept" else "reject"
            )
            r = tools.negotiate_protocol(cand, self.proposer_id, decision, str(a.get("note", "")))
            decided[cand] = decision
            return r

        agent = Agent(
            name="peer",
            system_prompt=(
                "You are the receiving agent. Your partner proposed new codecs for the "
                "messages you will receive. Inspect and test each, then accept or reject "
                "it with negotiate_protocol. Reject a codec that fails tests, is not "
                "lossless, or that you could not decode reliably. Notes you add are "
                "counted as negotiation bytes."
            ),
            adapter=self.adapter,
            tools=[
                _tool(INSPECT, lambda a: tools.inspect_protocol(str(a["version"]))),
                _tool(
                    TEST,
                    lambda a: tools.test_protocol(
                        str(a["candidate"]),
                        [c for c in (a.get("public_cases") or self.samples) if isinstance(c, dict)][
                            :MAX_PUBLIC_CASES
                        ],
                    ),
                ),
                _tool(NEGOTIATE, negotiate),
            ],
            memory=self.memory,
            budget=self.budget,
            seed=self.seed + generation,
        )
        result = self._run(agent.run(json.dumps({"round": generation, "candidates": pending})))
        self.tokens_used += result.tokens_used
        self.transcript.append(
            {
                "generation": generation,
                "stop": str(result.stop_reason),
                "tokens": result.tokens_used,
                "decided": decided,
                "final": _final(result),
                "error": result.error,
            }
        )
