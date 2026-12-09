"""The model interface every agent talks through.

Adapters are interchangeable: an OpenAI-compatible endpoint (the fastllm gateway)
or the deterministic mock. Each call returns the reply together with a ``CallRecord``
of what was asked and how, and ``Usage`` that says where its token counts came from.
"""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

Role = Literal["system", "user", "assistant", "tool"]
TokenProvenance = Literal["provider_reported", "estimated", "missing"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ChatMessage:
    role: Role
    content: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None


@dataclass(frozen=True)
class Usage:
    """Token counts. ``provenance`` says whether the provider reported them or they
    were estimated; counts that are unknown are None, never zero."""

    provenance: TokenProvenance
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None


@dataclass(frozen=True)
class CallRecord:
    """What a call asked for, recorded with every reply. Never holds a key."""

    adapter: str
    requested_model: str
    served_model: str | None
    quantization: str | None
    temperature: float
    max_tokens: int
    seed: int | None
    latency_seconds: float
    """Wall-clock time of the call, retries and backoff included."""
    retries: int = 0
    """Attempts that failed transiently before this reply."""


@dataclass(frozen=True)
class Completion:
    message: ChatMessage
    usage: Usage
    record: CallRecord
    extra: dict[str, Any] = field(default_factory=dict)


class ModelAdapter(Protocol):
    async def complete(
        self,
        messages: list[ChatMessage],
        tools: list[ToolSpec] | None = None,
        *,
        seed: int | None = None,
    ) -> Completion: ...
