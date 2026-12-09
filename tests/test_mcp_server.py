"""The MCP server's tool surface: names, typed schemas and explicit errors. No
database: a tools object whose session factory must never be reached."""

import asyncio
import uuid
from typing import Any

import pytest
from mcp import Client

from ace.codecs.runner import CodecRunner
from ace.mcp.server import TOOLS, build_server
from ace.mcp.tools import AgentContext, AgentTools, frame
from ace.store import FileStore


def _call(tools: AgentTools, name: str, args: dict[str, Any]) -> Any:
    """Call a tool over the MCP protocol, in memory, as an agent's client would."""

    async def go() -> Any:
        async with Client(build_server(tools)) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _tools(tmp_path: Any) -> AgentTools:
    def no_db() -> Any:
        raise AssertionError("input validation must fail before the database is touched")

    ctx = AgentContext(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    return AgentTools(ctx, no_db, FileStore(tmp_path), CodecRunner.__new__(CodecRunner))


def test_every_brief_tool_is_exposed_with_typed_schemas(tmp_path: Any) -> None:
    server = build_server(_tools(tmp_path))
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert set(tools) == set(TOOLS)
    send = tools["send_message"].input_schema
    assert set(send["required"]) == {"recipient", "protocol_version", "semantic_payload"}
    assert send["properties"]["semantic_payload"]["type"] == "object"
    neg = tools["negotiate_protocol"].input_schema["properties"]["decision"]
    assert neg["enum"] == ["accept", "reject"]
    for t in tools.values():
        assert t.description and t.output_schema, t.name


@pytest.mark.parametrize(
    ("tool", "args", "code"),
    [
        ("decode", {"protocol_version": "x", "data": "not base64!"}, "E_INPUT"),
        ("test_protocol", {"candidate": "x", "public_cases": []}, "E_INPUT"),
        (
            "negotiate_protocol",
            {"candidate": "x", "peer": "y", "decision": "accept", "note": "n" * 2000},
            "E_INPUT",
        ),
    ],
)
def test_bad_input_is_an_explicit_error(tmp_path: Any, tool: str, args: dict, code: str) -> None:  # type: ignore[type-arg]
    result = _call(_tools(tmp_path), tool, args)
    assert result.is_error
    assert f"{code}: " in result.content[0].text


def test_schema_violations_are_rejected_before_the_tool_runs(tmp_path: Any) -> None:
    result = _call(
        _tools(tmp_path), "negotiate_protocol", {"candidate": "x", "peer": "y", "decision": "maybe"}
    )
    assert result.is_error and "accept" in result.content[0].text


def test_the_frame_counts_its_own_bytes() -> None:
    wire, framing = frame("ab" * 32, b"x" * 200)
    assert wire[:2] == bytes([1, 0x10]) and wire[2:6] == bytes.fromhex("abababab")
    assert framing == 2 + 4 + 2 and wire[framing:] == b"x" * 200
