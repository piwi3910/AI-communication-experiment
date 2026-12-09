"""The MCP server exposing ``AgentTools`` to one agent.

One server instance serves one agent: the controller builds it with that agent's
``AgentContext`` and hands the agent nothing else. Input and output schemas come
from the typed signatures and pydantic models; failures become MCP tool errors
carrying the stable code.
"""

import functools
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError

from ace.mcp.tools import AgentTools, ToolError

TOOLS = (
    "send_message",
    "receive_messages",
    "encode",
    "decode",
    "inspect_protocol",
    "propose_protocol",
    "test_protocol",
    "negotiate_protocol",
    "request_promotion",
    "get_experiment_feedback",
)


def _explicit(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ToolError as e:
            raise MCPToolError(f"{e.code}: {e.message}") from None

    return call


def build_server(tools: AgentTools) -> MCPServer:
    server: MCPServer = MCPServer(
        name="ace-agent-tools",
        instructions=(
            "Tools for communicating with peer agents and evolving a shared protocol. "
            "See each tool's description. Proposals never activate themselves; only "
            "independent evaluation promotes a protocol."
        ),
    )
    for name in TOOLS:
        method = getattr(tools, name)
        server.add_tool(_explicit(method), name=name, description=_doc(name))
    return server


DOCS = {
    "send_message": "Encode a JSON payload with a protocol version and deliver it to a peer.",
    "receive_messages": "Messages addressed to you after `cursor`, decoded or raw per mode.",
    "encode": "Run a protocol version's encode in the sandbox. Returns base64 bytes.",
    "decode": "Run a protocol version's decode in the sandbox on base64 bytes.",
    "inspect_protocol": "Source, schema, dictionary and lineage of a protocol version.",
    "propose_protocol": "Register an immutable candidate version. Never activates it.",
    "test_protocol": "Round-trip your public cases through a candidate; reports resources.",
    "negotiate_protocol": "Record your acceptance or rejection of a peer's candidate.",
    "request_promotion": "Ask for independent evaluation of a candidate.",
    "get_experiment_feedback": "Aggregate feedback the evaluator has released to you.",
}


def _doc(name: str) -> str:
    return DOCS[name]
