import json
import logging
from dataclasses import asdict
from typing import Any

import httpx2
import pytest

from ace.config import ModelEndpoint
from ace.models import (
    ChatMessage,
    MockAdapter,
    OpenAICompatAdapter,
    ToolCall,
    ToolSpec,
    build_adapter,
)

SECRET = "sk-test-DO-NOT-LEAK-7f3a9c"
SEND = ToolSpec(
    name="send_message",
    description="send",
    parameters={"type": "object", "properties": {"text": {"type": "string"}}},
)


def _fake_gateway(seen: list[httpx2.Request]) -> httpx2.AsyncClient:
    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(
            200,
            json={
                "id": "c1",
                "object": "chat.completion",
                "created": 0,
                "model": "nvidia/Qwen3.6-35B-A3B-NVFP4",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "send_message",
                                        "arguments": '{"text": "red circle"}',
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 17,
                    "completion_tokens": 136,
                    "total_tokens": 153,
                    "completion_tokens_details": {"reasoning_tokens": 132},
                },
            },
        )

    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def _adapter(seen: list[httpx2.Request]) -> OpenAICompatAdapter:
    return OpenAICompatAdapter(
        base_url="http://gateway.test/v1",
        model="qwen3-6-35b-a3b",
        api_key=SECRET,
        temperature=0.0,
        max_tokens=256,
        quantization="NVFP4",
        http_client=_fake_gateway(seen),
    )


async def test_tool_calls_are_sent_and_parsed() -> None:
    seen: list[httpx2.Request] = []
    out = await _adapter(seen).complete([ChatMessage("user", "describe")], [SEND], seed=7)
    body = json.loads(seen[0].content)
    assert body["tools"][0]["function"]["name"] == "send_message"
    assert body["seed"] == 7
    assert out.message.tool_calls == (
        ToolCall(id="call_1", name="send_message", arguments={"text": "red circle"}),
    )


async def test_tokens_are_marked_provider_reported_with_reasoning() -> None:
    out = await _adapter([]).complete([ChatMessage("user", "x")])
    assert out.usage.provenance == "provider_reported"
    assert (out.usage.input_tokens, out.usage.output_tokens) == (17, 136)
    assert out.usage.reasoning_tokens == 132


async def test_call_record_has_model_quantization_decoding_and_seed() -> None:
    out = await _adapter([]).complete([ChatMessage("user", "x")], seed=3)
    r = out.record
    assert r.requested_model == "qwen3-6-35b-a3b"
    assert r.served_model == "nvidia/Qwen3.6-35B-A3B-NVFP4"
    assert (r.quantization, r.temperature, r.max_tokens, r.seed) == ("NVFP4", 0.0, 256, 3)


async def test_key_goes_only_in_the_auth_header(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    seen: list[httpx2.Request] = []
    adapter = _adapter(seen)
    out = await adapter.complete([ChatMessage("user", "hello")], [SEND])
    assert seen[0].headers["authorization"] == f"Bearer {SECRET}"
    assert SECRET not in seen[0].content.decode()
    assert SECRET not in caplog.text
    assert SECRET not in repr(adapter)
    assert SECRET not in json.dumps(asdict(out), default=str)


def test_build_adapter_reads_the_named_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    endpoint = ModelEndpoint(
        base_url="http://gateway.test/v1", model="m", api_key_env="ACE_TEST_KEY"
    )
    monkeypatch.delenv("ACE_TEST_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ACE_TEST_KEY"):
        build_adapter(endpoint)
    monkeypatch.setenv("ACE_TEST_KEY", SECRET)
    assert isinstance(build_adapter(endpoint), OpenAICompatAdapter)


# --- mock -----------------------------------------------------------------


async def test_mock_is_byte_identical_for_same_seed_and_input() -> None:
    msgs = [ChatMessage("system", "be brief"), ChatMessage("user", "target: red circle")]
    a = await MockAdapter(seed=5).complete(msgs)
    b = await MockAdapter(seed=5).complete(msgs)

    def timeless(c: object) -> str:  # latency is measured, so it varies run to run
        d = asdict(c)  # type: ignore[call-overload]
        d["record"].pop("latency_seconds")
        return json.dumps(d)

    assert timeless(a) == timeless(b)


async def test_mock_differs_with_seed_or_input() -> None:
    msgs = [ChatMessage("user", "x")]
    base = (await MockAdapter(seed=1).complete(msgs)).message.content
    assert (await MockAdapter(seed=2).complete(msgs)).message.content != base
    other = [ChatMessage("user", "y")]
    assert (await MockAdapter(seed=1).complete(other)).message.content != base


async def test_mock_can_be_scripted_with_tool_calls() -> None:
    call = ToolCall(id="t1", name="send_message", arguments={"text": "hi"})
    mock = MockAdapter.scripted([ChatMessage("assistant", None, (call,))])
    out = await mock.complete([ChatMessage("user", "go")], [SEND])
    assert out.message.tool_calls == (call,)
    with pytest.raises(RuntimeError, match="ran out"):
        await mock.complete([ChatMessage("user", "again")])


async def test_mock_tokens_are_estimates() -> None:
    out = await MockAdapter().complete([ChatMessage("user", "hello there")])
    assert out.usage.provenance == "estimated"
    assert out.usage.input_tokens and out.usage.input_tokens > 0


async def test_transient_failures_are_retried_and_counted() -> None:
    attempts = {"n": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return httpx2.Response(503, json={"error": {"message": "busy"}})
        return httpx2.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "hi"},
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            },
        )

    adapter = OpenAICompatAdapter(
        base_url="http://gw/v1",
        model="m",
        api_key="k",
        backoff_seconds=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    out = await adapter.complete([ChatMessage("user", "hello")])
    assert out.record.retries == 2 and attempts["n"] == 3


async def test_retries_stop_at_the_limit() -> None:
    import openai

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"error": {"message": "busy"}})

    adapter = OpenAICompatAdapter(
        base_url="http://gw/v1",
        model="m",
        api_key="k",
        backoff_seconds=0,
        max_retries=1,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    with pytest.raises(openai.InternalServerError):
        await adapter.complete([ChatMessage("user", "hello")])


async def test_the_mock_reports_no_reasoning_rather_than_zero() -> None:
    out = await MockAdapter.scripted([ChatMessage("assistant", "x")]).complete([])
    assert out.usage.reasoning_tokens is None
    assert out.record.latency_seconds > 0


def _sse(chunks: list[dict[str, Any]]) -> bytes:
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return body.encode()


def _chunk(delta: dict[str, Any] | None, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "nvidia/Qwen3.6-35B-A3B-NVFP4",
        "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": None}],
        "usage": usage,
    }


async def test_a_streamed_completion_is_assembled_with_provider_usage() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        call = {
            "index": 0,
            "id": "call_9",
            "type": "function",
            "function": {"name": "send_message", "arguments": '{"te'},
        }
        rest = {"index": 0, "function": {"arguments": 'xt": "hi"}'}}
        chunks = [
            _chunk({"role": "assistant", "content": "thinking "}),
            _chunk({"content": "done"}),
            _chunk({"tool_calls": [call]}),
            _chunk({"tool_calls": [rest]}),
            _chunk(None, {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}),
        ]
        return httpx2.Response(
            200, content=_sse(chunks), headers={"content-type": "text/event-stream"}
        )

    adapter = OpenAICompatAdapter(
        base_url="http://gateway.test/v1",
        model="qwen3-6-35b-a3b",
        api_key="k",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        stream=True,
    )
    c = await adapter.complete([ChatMessage("user", "go")], [SEND])
    body = json.loads(seen[0].content)
    assert body["stream"] is True and body["stream_options"] == {"include_usage": True}
    assert c.message.content == "thinking done"
    assert c.message.tool_calls == (ToolCall("call_9", "send_message", {"text": "hi"}),)
    assert (c.usage.provenance, c.usage.input_tokens, c.usage.output_tokens) == (
        "provider_reported",
        11,
        7,
    )
    assert c.record.served_model == "nvidia/Qwen3.6-35B-A3B-NVFP4"
