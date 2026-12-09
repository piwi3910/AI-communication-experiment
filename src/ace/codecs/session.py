"""Protocol sessions: one sender-receiver pair talking through an agent codec.

A session runs every encode and decode in the sandbox (``CodecRunner``). For a
stateful codec (docs/protocol-abi.md) it holds both sides' state: a message is
encoded with the sender's state and decoded with the receiver's, both states
advance to what the calls returned, and they must then be equal. The initial
state (with any dictionary artifact) is the session's one-time dictionary cost:
its canonical bytes are charged once, to the first message, so totals are exact.

A session lasts for one pair in one seed of a run, across that seed's episodes:
that is what lets a stateful codec learn from earlier messages.
"""

import base64
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ace.codecs.runner import (
    CaseResult,
    CodecFailure,
    CodecRunner,
    RoundTripReport,
    canonical,
    first_difference,
)
from ace.codecs.validation import is_stateful
from ace.mcp.tools import frame


@dataclass(frozen=True)
class Protocol:
    """A protocol version as an arm uses it."""

    version_hash: str
    source: str
    schema: dict[str, Any] = field(default_factory=dict)
    dictionary: bytes = b""
    setup_bytes: int = 0
    """One-time bytes spent to put this protocol in place (arm G: the migrated
    protocols), charged to the session's first message as setup."""

    @property
    def stateful(self) -> bool:
        return is_stateful(self.source)

    @property
    def label(self) -> str:
        return f"agent:{self.version_hash[:12]}"


@dataclass(frozen=True)
class Delivery:
    wire: bytes
    framing_bytes: int
    decoded: dict[str, Any]
    dictionary_bytes: int
    """One-time bytes charged to this message: the session's initial state and
    dictionary on its first message, 0 afterwards."""
    fuel_used: int | None
    setup_bytes: int = 0
    """``Protocol.setup_bytes`` on the session's first message, 0 afterwards."""
    error: str | None = None
    """Set when a probed receiver could not decode (``ace.probes``); ``decoded`` is
    then None."""


class ProtocolSession:
    def __init__(self, protocol: Protocol, runner: CodecRunner) -> None:
        self.protocol = protocol
        self.runner = runner
        self.messages = 0
        self._sender_state: Any = None
        self._receiver_state: Any = None
        self._setup_bytes = 0
        self._started = False
        self._mismatch_state: Any = None

    def _one(self, op: dict[str, Any], source: str | None = None) -> dict[str, Any]:
        result = self.runner.call(source or self.protocol.source, [op])
        if not result.ok:
            raise CodecFailure(result.error or "E_INTERNAL", result.message)
        (r,) = result.results
        if not r["ok"]:
            raise CodecFailure(r["error"], r["message"])
        r["_fuel"] = result.fuel_used
        return r

    def _start(self) -> None:
        if self._started:
            return
        self._started = True
        if self.protocol.stateful:
            state = self._one({"op": "initial_state"})["state"]
            self._sender_state = self._receiver_state = state
            self._setup_bytes = len(canonical(state))
        self._setup_bytes += len(self.protocol.dictionary)

    def send(self, payload: dict[str, Any]) -> Delivery:
        """Encode on the sender's side and decode on the receiver's. Raises
        ``CodecFailure`` (state then stays as it was)."""
        self._start()
        stateful = self.protocol.stateful
        enc_op: dict[str, Any] = {"op": "encode", "payload": payload}
        if stateful:
            enc_op["state"] = self._sender_state
        enc = self._one(enc_op)
        body = base64.b64decode(enc["data"])
        dec_op: dict[str, Any] = {"op": "decode", "data": enc["data"]}
        if stateful:
            dec_op["state"] = self._receiver_state
        dec = self._one(dec_op)
        if stateful:
            if canonical(enc["state"]) != canonical(dec["state"]):
                raise CodecFailure("E_ROUNDTRIP", "sender and receiver states diverged")
            self._sender_state, self._receiver_state = enc["state"], dec["state"]
        wire, framing = frame(self.protocol.version_hash, body)
        charged = self._setup_bytes if self.messages == 0 else 0
        setup = self.protocol.setup_bytes if self.messages == 0 else 0
        self.messages += 1
        fuel = (enc.get("_fuel") or 0) + (dec.get("_fuel") or 0)
        return Delivery(wire, framing, dec["payload"], charged, fuel, setup_bytes=setup)

    def send_probed(
        self,
        payload: dict[str, Any],
        *,
        channel: Callable[[bytes], bytes] | None = None,
        receiver: Protocol | None = None,
    ) -> Delivery:
        """``send`` through a probe (``ace.probes``): ``channel`` alters the body in
        transit, ``receiver`` is the protocol version the receiver runs. Encoding
        failures raise as in ``send``; a receiver that cannot decode yields a
        ``Delivery`` with ``error`` set. States are not required to agree: a corrupted
        message may desynchronize a stateful pair, and later messages measure that."""
        self._start()
        stateful = self.protocol.stateful
        enc_op: dict[str, Any] = {"op": "encode", "payload": payload}
        if stateful:
            enc_op["state"] = self._sender_state
        enc = self._one(enc_op)
        if stateful:
            self._sender_state = enc["state"]
        body = base64.b64decode(enc["data"])
        received = channel(body) if channel else body
        rx = receiver or self.protocol
        dec_op: dict[str, Any] = {"op": "decode", "data": base64.b64encode(received).decode()}
        if rx.stateful:
            if receiver is None:
                dec_op["state"] = self._receiver_state
            else:
                if self._mismatch_state is None:
                    self._mismatch_state = self._one({"op": "initial_state"}, rx.source)["state"]
                dec_op["state"] = self._mismatch_state
        wire, framing = frame(self.protocol.version_hash, body)
        charged = self._setup_bytes if self.messages == 0 else 0
        setup = self.protocol.setup_bytes if self.messages == 0 else 0
        self.messages += 1
        try:
            dec = self._one(dec_op, rx.source)
        except CodecFailure as e:
            return Delivery(
                wire,
                framing,
                {},
                charged,
                enc.get("_fuel"),
                setup_bytes=setup,
                error=f"{e.code}: {e.message}",
            )
        if rx.stateful:
            if receiver is None:
                self._receiver_state = dec["state"]
            else:
                self._mismatch_state = dec["state"]
        fuel = (enc.get("_fuel") or 0) + (dec.get("_fuel") or 0)
        return Delivery(wire, framing, dec["payload"], charged, fuel, setup_bytes=setup)

    @property
    def state_bytes(self) -> int:
        """Current size of the shared state (for reporting); 0 for stateless codecs."""
        return len(canonical(self._sender_state)) if self.protocol.stateful else 0


def describe(protocol: Protocol) -> str:
    """What the sender is told about the protocol: its declared payload schema."""
    return json.dumps(protocol.schema, sort_keys=True) if protocol.schema else "any JSON object"


def stateful_round_trip(
    runner: CodecRunner, source: str, payloads: list[dict[str, Any]]
) -> RoundTripReport:
    """Send the payloads in order through two fresh sessions of a stateful codec:
    the second must produce the same bytes (determinism) and every decode must equal
    its payload. Each case's encoded size includes the dictionary it was charged."""
    protocol = Protocol("00" * 32, source)
    started = time.perf_counter()
    first, second = ProtocolSession(protocol, runner), ProtocolSession(protocol, runner)
    cases: list[CaseResult] = []
    fuel = 0
    for payload in payloads:
        raw = len(canonical(payload))
        try:
            a = first.send(payload)
            b = second.send(payload)
        except CodecFailure as e:
            cases.append(CaseResult(False, e.code, e.message, raw))
            break  # the sessions' states are no longer comparable
        fuel += (a.fuel_used or 0) + (b.fuel_used or 0)
        size = len(a.wire) - a.framing_bytes + a.dictionary_bytes
        if a.wire != b.wire:
            cases.append(CaseResult(False, "E_NONDETERMINISTIC", "encodings differ", raw, size))
        elif canonical(a.decoded) != canonical(payload):
            cases.append(
                CaseResult(False, "E_ROUNDTRIP", first_difference(payload, a.decoded), raw, size)
            )
        else:
            cases.append(CaseResult(True, raw_bytes=raw, encoded_bytes=size))
    return RoundTripReport(None, "", cases, fuel, time.perf_counter() - started)
