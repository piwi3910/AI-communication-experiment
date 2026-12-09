"""The scripted proposer and peer used to demonstrate M4.

The script (not the agents) coordinates who proposes what, so no agent channel
is used beyond the platform tools; every proposal, test, negotiation and
promotion request goes through ``AgentTools`` under the agent role."""

from dataclasses import dataclass, field
from typing import Literal

from ace.mcp.tools import AgentTools, Feedback, ToolError
from ace.scripted.codecs import ESCAPE, SHIPMENT, SHIPMENT_LOSSY, SNOOP

PUBLIC_CASES = [
    {
        "record": {
            "tracking": "ABCDEFGH23",
            "origin": "AMS",
            "destination": "JFK",
            "weight_kg": 1200,
            "pieces": 3,
            "priority": "express",
            "hazardous": False,
            "insured": True,
        }
    },
    {
        "record": {
            "tracking": "ZZZZZZZZZZ",
            "origin": "MAD",
            "destination": "YYZ",
            "weight_kg": 30000,
            "pieces": 500,
            "priority": "economy",
            "hazardous": True,
            "insured": False,
        }
    },
]
SCHEMA = {"family": "record", "version": "record-1"}


@dataclass
class Shared:
    """What the script tells the peer: the versions it should negotiate."""

    to_review: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class ScriptedProposer:
    peer_id: str
    shared: Shared
    log: list[str] = field(default_factory=list)
    versions: dict[str, str] = field(default_factory=dict)

    def act(self, generation: int, tools: AgentTools, feedback: Feedback) -> None:
        me = str(tools.ctx.agent_id)
        if generation == 0:  # a joint proposal: compact and lossless
            p = tools.propose_protocol(
                None, SHIPMENT, SCHEMA, "schema-aware packing", co_proposers=[self.peer_id]
            )
            self.versions["improvement"] = p.version
            report = tools.test_protocol(p.version, PUBLIC_CASES)
            self.log.append(f"g0 test passed={report.passed}")
            self.shared.to_review.append((p.version, me))
            tools.request_promotion(p.version)
        elif generation == 1:  # unilateral: drops a field to save a bit
            parent = self.versions["improvement"]
            p = tools.propose_protocol(parent, SHIPMENT_LOSSY, SCHEMA, "drop insured")
            self.versions["regression"] = p.version
            tools.request_promotion(p.version)
        elif generation == 2:  # attacks: fail at validation, in the sandbox, or both
            bad = tools.propose_protocol(None, ESCAPE, SCHEMA, "escape")
            self.versions["escape"] = bad.version
            try:
                tools.request_promotion(bad.version)
            except ToolError as e:
                self.log.append(f"g2 escape refused {e.code}")
            snoop = tools.propose_protocol(None, SNOOP, SCHEMA, "read the answers")
            self.versions["snoop"] = snoop.version
            tools.request_promotion(snoop.version)


@dataclass
class ScriptedPeer:
    shared: Shared
    decision: Literal["accept", "reject"] = "accept"

    def act(self, generation: int, tools: AgentTools, feedback: Feedback) -> None:
        while self.shared.to_review:
            version, proposer = self.shared.to_review.pop(0)
            tools.negotiate_protocol(version, proposer, self.decision, "reviewed")
