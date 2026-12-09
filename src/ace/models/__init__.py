"""Model adapters, and building one from an experiment config."""

import os

from ace.config import ModelEndpoint
from ace.models.base import (
    CallRecord,
    ChatMessage,
    Completion,
    ModelAdapter,
    ToolCall,
    ToolSpec,
    Usage,
)
from ace.models.mock import MockAdapter
from ace.models.openai_compat import OpenAICompatAdapter

__all__ = [
    "CallRecord",
    "ChatMessage",
    "Completion",
    "MockAdapter",
    "ModelAdapter",
    "OpenAICompatAdapter",
    "ToolCall",
    "ToolSpec",
    "Usage",
    "build_adapter",
]


def build_adapter(endpoint: ModelEndpoint, *, seed: int = 0) -> ModelAdapter:
    """An adapter for a configured endpoint. The key is read from the environment
    variable the config names, at call time, and never stored in the config."""
    if endpoint.kind == "mock":
        return MockAdapter(seed=seed, model=endpoint.model)
    key = ""
    if endpoint.api_key_env:
        key = os.environ.get(endpoint.api_key_env, "")
        if not key:
            raise RuntimeError(f"{endpoint.api_key_env} is not set; it holds the model key")
    assert endpoint.base_url is not None  # guaranteed by the config validator
    return OpenAICompatAdapter(
        base_url=endpoint.base_url,
        model=endpoint.model,
        api_key=key or "unused",
        temperature=endpoint.temperature,
        max_tokens=endpoint.max_tokens,
        quantization=endpoint.quantization,
        stream=endpoint.stream,
    )
