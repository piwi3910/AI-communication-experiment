"""Adapter for OpenAI-compatible chat endpoints, such as the fastllm gateway.

The API key is held privately and sent only in the Authorization header. It is not
part of the adapter's repr, any ``CallRecord``, any message or any log line.
"""

import asyncio
import json
import logging
import time
from typing import Any

import httpx2
from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    InternalServerError,
    RateLimitError,
)

from ace.models.base import (
    CallRecord,
    ChatMessage,
    Completion,
    ToolCall,
    ToolSpec,
    Usage,
)

log = logging.getLogger(__name__)

TRANSIENT = (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError)


class OpenAICompatAdapter:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        quantization: str | None = None,
        http_client: httpx2.AsyncClient | None = None,
        timeout_seconds: float = 300.0,
        max_retries: int = 2,
        backoff_seconds: float = 0.5,
        stream: bool = False,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.quantization = quantization
        self._client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            http_client=http_client,
            timeout=timeout_seconds,
            max_retries=0,  # retries are ours, so each one is counted
        )
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.stream = stream
        """Stream completions: headers arrive at once, so a gateway's header timeout
        cannot cut off a long generation. Usage is requested in the final chunk."""

    def __repr__(self) -> str:
        return f"OpenAICompatAdapter(base_url={self.base_url!r}, model={self.model!r})"

    async def complete(
        self,
        messages: list[ChatMessage],
        tools: list[ToolSpec] | None = None,
        *,
        seed: int | None = None,
    ) -> Completion:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": [_to_wire(m) for m in messages],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if seed is not None:
            kwargs["seed"] = seed
        if tools:
            kwargs["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
        started = time.perf_counter()
        retries = 0
        while True:
            try:
                if self.stream:
                    content, calls, served, usage = await self._streamed(kwargs)
                else:
                    response = await self._client.chat.completions.create(**kwargs)
                    choice = response.choices[0].message
                    content, served, usage = choice.content, response.model, response.usage
                    calls = tuple(
                        ToolCall(
                            id=c.id,
                            name=c.function.name,
                            arguments=_parse_arguments(c.function.arguments),
                        )
                        for c in (choice.tool_calls or [])
                    )
                break
            except TRANSIENT:
                if retries >= self.max_retries:
                    raise
                await asyncio.sleep(self.backoff_seconds * 2**retries)
                retries += 1
        latency = time.perf_counter() - started
        log.debug("completion from %s model=%s in %.2fs", self.base_url, self.model, latency)
        return Completion(
            message=ChatMessage(role="assistant", content=content, tool_calls=calls),
            usage=_usage(usage),
            record=CallRecord(
                adapter="openai",
                requested_model=self.model,
                served_model=served,
                quantization=self.quantization,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
                seed=seed,
                latency_seconds=latency,
                retries=retries,
            ),
        )

    async def aclose(self) -> None:
        """Close the HTTP client while its event loop is still running."""
        await self._client.close()

    async def _streamed(
        self, kwargs: dict[str, Any]
    ) -> tuple[str | None, tuple[ToolCall, ...], str, Any]:
        """Assemble a streamed completion: text, tool calls (by index), the served
        model and the usage the provider reports in the final chunk."""
        stream = await self._client.chat.completions.create(
            **kwargs, stream=True, stream_options={"include_usage": True}
        )
        text: list[str] = []
        parts: dict[int, dict[str, Any]] = {}
        served, usage = self.model, None
        async for chunk in stream:
            served = chunk.model or served
            if chunk.usage is not None:
                usage = chunk.usage
            for choice in chunk.choices:
                delta = choice.delta
                if delta.content:
                    text.append(delta.content)
                for tc in delta.tool_calls or []:
                    part = parts.setdefault(tc.index, {"id": None, "name": "", "args": []})
                    if tc.id:
                        part["id"] = tc.id
                    if tc.function is not None:
                        part["name"] += tc.function.name or ""
                        part["args"].append(tc.function.arguments or "")
        calls = tuple(
            ToolCall(
                id=p["id"] or f"call_{i}",
                name=p["name"],
                arguments=_parse_arguments("".join(p["args"])),
            )
            for i, p in sorted(parts.items())
        )
        return ("".join(text) or None), calls, served, usage


def _to_wire(m: ChatMessage) -> dict[str, Any]:
    wire: dict[str, Any] = {"role": m.role, "content": m.content}
    if m.tool_calls:
        wire["tool_calls"] = [
            {
                "id": c.id,
                "type": "function",
                "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
            }
            for c in m.tool_calls
        ]
    if m.tool_call_id is not None:
        wire["tool_call_id"] = m.tool_call_id
    return wire


def _parse_arguments(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {"_unparsed": raw}
    return value if isinstance(value, dict) else {"_value": value}


def _usage(usage: Any) -> Usage:
    if usage is None:
        return Usage(provenance="missing")
    details = getattr(usage, "completion_tokens_details", None)
    reasoning = getattr(details, "reasoning_tokens", None) if details else None
    return Usage(
        provenance="provider_reported",
        input_tokens=usage.prompt_tokens,
        output_tokens=usage.completion_tokens,
        reasoning_tokens=reasoning,
    )
