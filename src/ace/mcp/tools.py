"""The agent-facing tools, as plain methods over the database and the sandbox.

Each call runs in its own transaction under the agent database role, so the
database itself refuses anything an agent must not do (activate, score, read the
evaluator's tables). The calling agent's identity, population, episode and
experimental mode come from the ``AgentContext`` the controller binds to the
connection, never from tool arguments. docs/mcp-tools.md specifies every tool.

What agents never see: hidden tasks, answers, scores, evaluation evidence,
timestamps, artifact names or other agents' messages. Errors carry a stable code
and a message that names nothing outside the caller's scope; an unknown version
and a version of another population give the same error, so a tool is not an
existence oracle.
"""

import base64
import binascii
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ace.codecs.runner import CodecFailure, CodecRunner, canonical
from ace.codecs.validation import is_stateful, validate_source
from ace.db import models as m
from ace.registry import Registry
from ace.store import ArtifactStore

Mode = Literal["decoded", "raw"]
MAX_PUBLIC_CASES = 64
MAX_NOTE_BYTES = 1024
FRAME_VERSION = 1
AGENT_CODEC_ID = 0x10
VERSION_TAG_BYTES = 4
UNUSABLE = ("quarantined", "rejected")


class ToolError(Exception):
    """An explicit, agent-visible failure: a stable code and a scoped message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class AgentContext:
    agent_id: uuid.UUID
    population_id: uuid.UUID
    episode_id: uuid.UUID
    mode: Mode = "decoded"


class Delivery(BaseModel):
    seq: int
    raw_bytes: int = Field(description="Canonical JSON bytes of the payload")
    wire_bytes: int = Field(description="Everything transmitted, framing included")
    framing_bytes: int


class ReceivedMessage(BaseModel):
    seq: int
    sender: str
    protocol_version: str | None
    wire_bytes: int
    payload: dict[str, Any] | None = Field(
        default=None, description="Decoded payload (decoded mode, when decoding succeeded)"
    )
    symbols: str | None = Field(default=None, description="Base64 codec body (raw mode)")
    error: str | None = Field(default=None, description="Error code if decoding failed")


class Inbox(BaseModel):
    messages: list[ReceivedMessage]
    cursor: int = Field(description="Pass back to receive only newer messages")


class Encoded(BaseModel):
    data: str = Field(description="Base64 codec body")
    size: int


class Decoded(BaseModel):
    payload: dict[str, Any]


class ProtocolInfo(BaseModel):
    version: str
    parent: str | None
    status: str
    abi_version: int
    source: str
    schema_: dict[str, Any] = Field(alias="schema")
    dictionary: str | None = Field(description="Base64 dictionary, if any")
    dictionary_bytes: int
    rationale: str
    lineage: list[str] = Field(description="This version and its ancestors, nearest first")
    active: bool


class ProposalResult(BaseModel):
    version: str
    status: str
    created: bool
    problems: list[str]


class CaseReport(BaseModel):
    ok: bool
    error: str | None
    message: str = Field(
        default="",
        description="Why the case failed: the codec's own error, or the first difference",
    )
    raw_bytes: int
    encoded_bytes: int | None


class TestReport(BaseModel):
    passed: bool
    error: str | None
    cases: list[CaseReport]
    fuel_used: int | None
    seconds: float


class NegotiationResult(BaseModel):
    candidate: str
    decision: str
    traffic_bytes: int


class PromotionRequest(BaseModel):
    candidate: str
    scheduled: bool = Field(description="False if a request was already pending")


class FeedbackItem(BaseModel):
    seq: int
    aggregates: dict[str, Any]


class Feedback(BaseModel):
    items: list[FeedbackItem]


def frame(version_hash: str, body: bytes) -> tuple[bytes, int]:
    """Platform frame around an agent codec body: frame version, codec id, a short
    version tag, LEB128 length. Returns the frame and its framing byte count."""
    head = bytearray([FRAME_VERSION, AGENT_CODEC_ID])
    head += bytes.fromhex(version_hash)[:VERSION_TAG_BYTES]
    n = len(body)
    while True:
        b = n & 0x7F
        n >>= 7
        head.append(b | 0x80 if n else b)
        if not n:
            break
    return bytes(head) + body, len(head)


def _b64(data: str) -> bytes:
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ToolError("E_INPUT", "data must be base64") from e


def _payload(payload: Any) -> bytes:
    if not isinstance(payload, dict):
        raise ToolError("E_INPUT", "a payload is a JSON object")
    try:
        return canonical(payload)
    except (TypeError, ValueError) as e:
        raise ToolError("E_INPUT", "the payload is not valid JSON") from e


class AgentTools:
    """The nine agent tools. ``sessions`` opens a session on the agent database
    role's engine; ``role`` (tests) narrows an owner connection with SET LOCAL ROLE."""

    def __init__(
        self,
        ctx: AgentContext,
        sessions: Callable[[], Session],
        store: ArtifactStore,
        runner: CodecRunner,
        *,
        role: Literal["ace_agent"] | None = None,
    ) -> None:
        self.ctx = ctx
        self.sessions = sessions
        self.store = store
        self.runner = runner
        self.role = role

    def _session(self) -> Session:
        s = self.sessions()
        s.begin()
        if self.role == "ace_agent":
            s.execute(text("SET LOCAL ROLE ace_agent"))
        return s

    def _version(self, s: Session, version: str) -> m.ProtocolVersion:
        row = s.scalar(
            select(m.ProtocolVersion).where(
                m.ProtocolVersion.population_id == self.ctx.population_id,
                m.ProtocolVersion.version_hash == version,
            )
        )
        if row is None:
            raise ToolError("E_UNKNOWN_VERSION", "no such protocol version in your population")
        return row

    def _runnable(
        self, s: Session, version: str, *, stateful_ok: bool = False
    ) -> tuple[m.ProtocolVersion, str]:
        v = self._version(s, version)
        if v.status in UNUSABLE:
            raise ToolError("E_UNUSABLE", f"a {v.status} version cannot run")
        source = self.store.get(v.source_artifact_hash).decode()
        if is_stateful(source) and not stateful_ok:
            raise ToolError(
                "E_UNSUPPORTED", "a stateful codec runs only in sessions and test_protocol"
            )
        return v, source

    def _peer(self, s: Session, peer: str) -> uuid.UUID:
        try:
            pid = uuid.UUID(peer)
        except ValueError as e:
            raise ToolError("E_UNKNOWN_AGENT", "no such agent in your population") from e
        found = s.scalar(
            select(m.Agent.id).where(
                m.Agent.id == pid, m.Agent.population_id == self.ctx.population_id
            )
        )
        if found is None or found == self.ctx.agent_id:
            raise ToolError("E_UNKNOWN_AGENT", "no such agent in your population")
        return pid

    def _encode(self, source: str, payload: dict[str, Any]) -> bytes:
        try:
            return self.runner.encode(source, payload)
        except CodecFailure as e:
            raise ToolError(e.code, e.message) from e

    def _decode(self, source: str, data: bytes) -> dict[str, Any]:
        try:
            return self.runner.decode(source, data)
        except CodecFailure as e:
            raise ToolError(e.code, e.message) from e

    # messaging

    def send_message(
        self, recipient: str, protocol_version: str, semantic_payload: dict[str, Any]
    ) -> Delivery:
        raw = _payload(semantic_payload)
        with self._session() as s:
            to = self._peer(s, recipient)
            v, source = self._runnable(s, protocol_version)
            body = self._encode(source, semantic_payload)
            wire, framing = frame(v.version_hash, body)
            digest = Registry(s, self.store).artifact(wire, "application/octet-stream")
            for _ in range(3):
                seq = (
                    s.scalar(
                        select(func.max(m.Message.seq)).where(
                            m.Message.episode_id == self.ctx.episode_id
                        )
                    )
                    or 0
                ) + 1
                try:
                    with s.begin_nested():
                        s.add(
                            m.Message(
                                episode_id=self.ctx.episode_id,
                                seq=seq,
                                sender_agent_id=self.ctx.agent_id,
                                recipient_agent_id=to,
                                protocol_version_id=v.id,
                                payload_artifact_hash=digest,
                                raw_bytes=len(raw),
                                wire_bytes=len(wire),
                                framing_bytes=framing,
                                codec=f"agent:{v.version_hash[:12]}",
                            )
                        )
                    break
                except IntegrityError:
                    continue
            else:
                raise ToolError("E_BUSY", "could not order the message; retry")
            s.commit()
        return Delivery(seq=seq, raw_bytes=len(raw), wire_bytes=len(wire), framing_bytes=framing)

    def receive_messages(self, cursor: int = 0) -> Inbox:
        with self._session() as s:
            rows = s.execute(
                select(
                    m.Message.seq,
                    m.Message.sender_agent_id,
                    m.Message.payload_artifact_hash,
                    m.Message.wire_bytes,
                    m.Message.framing_bytes,
                    m.ProtocolVersion.version_hash,
                    m.ProtocolVersion.source_artifact_hash,
                )
                .outerjoin(m.ProtocolVersion, m.ProtocolVersion.id == m.Message.protocol_version_id)
                .where(
                    m.Message.episode_id == self.ctx.episode_id,
                    m.Message.recipient_agent_id == self.ctx.agent_id,
                    m.Message.seq > cursor,
                )
                .order_by(m.Message.seq)
                .limit(100)
            ).all()
        out: list[ReceivedMessage] = []
        for r in rows:
            body = self.store.get(r.payload_artifact_hash)[r.framing_bytes :]
            msg = ReceivedMessage(
                seq=r.seq,
                sender=str(r.sender_agent_id),
                protocol_version=r.version_hash,
                wire_bytes=r.wire_bytes,
            )
            if self.ctx.mode == "raw" or r.source_artifact_hash is None:
                msg.symbols = base64.b64encode(body).decode()
            else:
                try:
                    msg.payload = self._decode(
                        self.store.get(r.source_artifact_hash).decode(), body
                    )
                except ToolError as e:
                    msg.error = e.code
            out.append(msg)
        return Inbox(messages=out, cursor=out[-1].seq if out else cursor)

    # codecs

    def encode(self, protocol_version: str, payload: dict[str, Any]) -> Encoded:
        _payload(payload)
        with self._session() as s:
            _, source = self._runnable(s, protocol_version)
        data = self._encode(source, payload)
        return Encoded(data=base64.b64encode(data).decode(), size=len(data))

    def decode(self, protocol_version: str, data: str) -> Decoded:
        raw = _b64(data)
        with self._session() as s:
            _, source = self._runnable(s, protocol_version)
        return Decoded(payload=self._decode(source, raw))

    def inspect_protocol(self, version: str) -> ProtocolInfo:
        with self._session() as s:
            v = self._version(s, version)
            reg = Registry(s, self.store)
            ids = reg.lineage(v.id)
            hashes = dict(
                s.execute(
                    select(m.ProtocolVersion.id, m.ProtocolVersion.version_hash).where(
                        m.ProtocolVersion.id.in_(ids)
                    )
                ).all()
            )
            active = reg.active(self.ctx.population_id) == v.id
            dictionary = (
                self.store.get(v.dictionary_artifact_hash) if v.dictionary_artifact_hash else None
            )
            return ProtocolInfo(
                version=v.version_hash,
                parent=hashes.get(v.parent_id) if v.parent_id else None,
                status=v.status,
                abi_version=v.abi_version,
                source=self.store.get(v.source_artifact_hash).decode(),
                schema=v.schema,
                dictionary=base64.b64encode(dictionary).decode() if dictionary else None,
                dictionary_bytes=len(dictionary or b""),
                rationale=v.rationale,
                lineage=[hashes[i] for i in ids],
                active=active,
            )

    # evolution

    def propose_protocol(
        self,
        parent_version: str | None,
        source: str,
        schema: dict[str, Any],
        rationale: str,
        co_proposers: list[str] | None = None,
    ) -> ProposalResult:
        """``co_proposers`` makes it a joint proposal: each named peer must accept it
        with negotiate_protocol before the evaluator will promote it."""
        with self._session() as s:
            co = sorted({str(self._peer(s, peer)) for peer in co_proposers or []})
            parent = self._version(s, parent_version) if parent_version else None
            p = Registry(s, self.store, actor=f"agent:{self.ctx.agent_id}").propose(
                self.ctx.population_id,
                source,
                schema,
                parent_id=parent.id if parent else None,
                rationale=rationale,
                proposed_by=self.ctx.agent_id,
            )
            if p.created:
                s.add(
                    m.Proposal(
                        protocol_version_id=p.version_id,
                        parent_version_id=parent.id if parent else None,
                        proposer_agent_id=self.ctx.agent_id,
                        co_proposers=co,
                        rationale=rationale,
                    )
                )
            s.commit()
        return ProposalResult(
            version=p.version_hash,
            status=p.status,
            created=p.created,
            problems=[pr.message for pr in p.problems],
        )

    def test_protocol(self, candidate: str, public_cases: list[dict[str, Any]]) -> TestReport:
        if not 1 <= len(public_cases) <= MAX_PUBLIC_CASES:
            raise ToolError("E_INPUT", f"give between 1 and {MAX_PUBLIC_CASES} public cases")
        for case in public_cases:
            _payload(case)
        with self._session() as s:
            v, source = self._runnable(s, candidate, stateful_ok=True)
            version_id = v.id
        report = self.runner.round_trip(source, public_cases)
        with self._session() as s:
            reg = Registry(s, self.store, actor=f"agent:{self.ctx.agent_id}")
            summary = {
                "cases": len(public_cases),
                "passed": sum(c.ok for c in report.cases),
                "fuel_used": report.fuel_used,
            }
            if report.passed:
                reg.record(version_id, "tested", summary)
            else:
                failed = next((c for c in report.cases if not c.ok), None)
                code = report.error or (failed.error if failed else None) or "E_INTERNAL"
                why = report.message or (failed.message if failed else "")
                reg.log_failure(version_id, "test_protocol", code, why[:300])
            s.commit()
        return TestReport(
            passed=report.passed,
            error=report.error,
            cases=[
                CaseReport(
                    ok=c.ok,
                    error=c.error,
                    message=c.message[:300],
                    raw_bytes=c.raw_bytes,
                    encoded_bytes=c.encoded_bytes,
                )
                for c in report.cases
            ],
            fuel_used=report.fuel_used,
            seconds=round(report.seconds, 3),
        )

    def negotiate_protocol(
        self, candidate: str, peer: str, decision: Literal["accept", "reject"], note: str = ""
    ) -> NegotiationResult:
        if decision not in ("accept", "reject"):
            raise ToolError("E_INPUT", "decision is accept or reject")
        if len(note.encode()) > MAX_NOTE_BYTES:
            raise ToolError("E_INPUT", f"a note is at most {MAX_NOTE_BYTES} bytes")
        traffic = len(
            canonical({"candidate": candidate, "peer": peer, "decision": decision, "note": note})
        )
        with self._session() as s:
            proposer = self._peer(s, peer)
            v = self._version(s, candidate)
            proposal = s.scalar(
                select(m.Proposal.id).where(
                    m.Proposal.protocol_version_id == v.id,
                    m.Proposal.proposer_agent_id == proposer,
                )
            )
            if proposal is None:
                raise ToolError("E_NOT_PROPOSED", "that agent did not propose this version")
            s.add(
                m.Negotiation(
                    proposal_id=proposal,
                    peer_agent_id=self.ctx.agent_id,
                    decision=decision,
                    traffic_bytes=traffic,
                )
            )
            Registry(s, self.store, actor=f"agent:{self.ctx.agent_id}").record(
                v.id, "negotiated", {"decision": decision, "traffic_bytes": traffic}
            )
            s.commit()
        return NegotiationResult(candidate=candidate, decision=decision, traffic_bytes=traffic)

    def request_promotion(self, candidate: str) -> PromotionRequest:
        with self._session() as s:
            v = self._version(s, candidate)
            if v.status != "candidate":
                raise ToolError("E_UNUSABLE", f"a {v.status} version cannot be promoted")
            if validate_source(self.store.get(v.source_artifact_hash).decode()):
                raise ToolError("E_UNUSABLE", "the source fails validation")
            kinds = list(
                s.scalars(
                    select(m.ProtocolEvent.kind)
                    .where(m.ProtocolEvent.protocol_version_id == v.id)
                    .order_by(m.ProtocolEvent.seq)
                )
            )
            answered = ("evaluated", "rejected", "activated", "quarantined")
            requests = [i for i, k in enumerate(kinds) if k == "promotion_requested"]
            pending = bool(requests) and not any(k in answered for k in kinds[requests[-1] :])
            if not pending:
                Registry(s, self.store, actor=f"agent:{self.ctx.agent_id}").record(
                    v.id, "promotion_requested", {}
                )
            s.commit()
        return PromotionRequest(candidate=candidate, scheduled=not pending)

    def get_experiment_feedback(self, after: int = 0) -> Feedback:
        with self._session() as s:
            rows = s.execute(
                select(m.ApprovedFeedback.seq, m.ApprovedFeedback.aggregates)
                .where(
                    m.ApprovedFeedback.population_id == self.ctx.population_id,
                    m.ApprovedFeedback.seq > after,
                )
                .order_by(m.ApprovedFeedback.seq)
            ).all()
        return Feedback(items=[FeedbackItem(seq=r.seq, aggregates=r.aggregates) for r in rows])
