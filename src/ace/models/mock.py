"""A deterministic mock model, so every stage runs without a real model.

Given the same seed and the same messages, it returns byte-identical replies. It can
be scripted with exact replies (including tool calls) for tests that need them.
Token counts are estimates (about four characters a token) and say so.
"""

import hashlib
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict

from ace.models.base import CallRecord, ChatMessage, Completion, ToolSpec, Usage

Responder = Callable[[list[ChatMessage], list[ToolSpec], int], ChatMessage]


def estimate_tokens(text: str) -> int:
    return max(1, -(-len(text) // 4)) if text else 0


def _digest(messages: list[ChatMessage], seed: int) -> str:
    payload = json.dumps([asdict(m) for m in messages], sort_keys=True, default=str)
    return hashlib.sha256(f"{seed}\x00{payload}".encode()).hexdigest()


def echo_responder(messages: list[ChatMessage], tools: list[ToolSpec], seed: int) -> ChatMessage:
    """The default: a reply derived only from the seed and the conversation."""
    return ChatMessage(role="assistant", content=f"mock:{_digest(messages, seed)[:16]}")


class MockAdapter:
    def __init__(
        self,
        responder: Responder = echo_responder,
        *,
        seed: int = 0,
        model: str = "mock-v1",
    ) -> None:
        self.responder = responder
        self.seed = seed
        self.model = model
        self.calls: list[list[ChatMessage]] = []

    @classmethod
    def scripted(cls, replies: Sequence[ChatMessage], **kwargs: object) -> "MockAdapter":
        """Return ``replies`` in order, one per call; running out is an error."""
        queue = list(replies)

        def responder(_m: list[ChatMessage], _t: list[ToolSpec], _s: int) -> ChatMessage:
            if not queue:
                raise RuntimeError("scripted mock ran out of replies")
            return queue.pop(0)

        return cls(responder, **kwargs)  # type: ignore[arg-type]

    async def complete(
        self,
        messages: list[ChatMessage],
        tools: list[ToolSpec] | None = None,
        *,
        seed: int | None = None,
    ) -> Completion:
        effective = self.seed if seed is None else seed
        self.calls.append(list(messages))
        started = time.perf_counter()
        reply = self.responder(list(messages), list(tools or []), effective)
        latency = time.perf_counter() - started
        prompt = json.dumps([asdict(m) for m in messages], default=str)
        answer = (reply.content or "") + json.dumps([asdict(c) for c in reply.tool_calls])
        return Completion(
            message=reply,
            usage=Usage(
                provenance="estimated",
                input_tokens=estimate_tokens(prompt),
                output_tokens=estimate_tokens(answer),
                reasoning_tokens=None,  # a mock does not reason: unknown, not zero
            ),
            record=CallRecord(
                adapter="mock",
                requested_model=self.model,
                served_model=self.model,
                quantization=None,
                temperature=0.0,
                max_tokens=0,
                seed=effective,
                latency_seconds=latency,
            ),
        )
