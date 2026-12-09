"""Running an agent codec: validate it, then call it only inside the sandbox.

``CodecRunner`` is the one way the platform calls agent code. Source that fails
validation never reaches the sandbox; the caller gets ``E_VALIDATION`` with the
reasons, which the registry records when it quarantines the candidate.
"""

import base64
import json
from dataclasses import dataclass, field
from typing import Any

from ace.codecs.validation import Problem, is_stateful, validate_source
from ace.sandbox import Limits, SandboxPool, SandboxResult, default_pool


class CodecFailure(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def first_difference(expected: Any, got: Any, path: str = "payload") -> str:
    """Where a decoded value first departs from the original, for the codec's author.
    Both values are the author's own test payloads, so nothing hidden is revealed."""

    def short(v: Any) -> str:
        return json.dumps(v, sort_keys=True, ensure_ascii=False, default=repr)[:80]

    if isinstance(expected, dict) and isinstance(got, dict):
        for key in sorted(set(expected) | set(got), key=str):
            if key not in got:
                return f"{path}.{key} is missing after decode"
            if key not in expected:
                return f"{path}.{key} appeared after decode"
            if canonical(expected[key]) != canonical(got[key]):
                return first_difference(expected[key], got[key], f"{path}.{key}")
    if isinstance(expected, list) and isinstance(got, list) and len(expected) == len(got):
        for i, (a, b) in enumerate(zip(expected, got, strict=True)):
            if canonical(a) != canonical(b):
                return first_difference(a, b, f"{path}[{i}]")
    return f"{path}: expected {short(expected)}, decoded {short(got)}"


@dataclass
class CaseResult:
    ok: bool
    error: str | None = None
    message: str = ""
    raw_bytes: int = 0
    encoded_bytes: int | None = None


@dataclass
class RoundTripReport:
    """Public test results with the resources one sandbox call used."""

    error: str | None
    message: str
    cases: list[CaseResult] = field(default_factory=list)
    fuel_used: int | None = None
    seconds: float = 0.0
    problems: list[Problem] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.error is None and all(c.ok for c in self.cases)


class CodecRunner:
    def __init__(self, pool: SandboxPool | None = None, limits: Limits | None = None) -> None:
        self.pool = pool or default_pool()
        self.limits = limits or Limits()

    def call(self, source: str, ops: list[dict[str, Any]]) -> SandboxResult:
        problems = validate_source(source)
        if problems:
            return SandboxResult("E_VALIDATION", "; ".join(p.message for p in problems))
        return self.pool.run(source, ops, self.limits)

    def _one(self, source: str, op: dict[str, Any]) -> dict[str, Any]:
        result = self.call(source, [op])
        if not result.ok:
            raise CodecFailure(result.error or "E_INTERNAL", result.message)
        (r,) = result.results
        if not r["ok"]:
            raise CodecFailure(r["error"], r["message"])
        return r

    def encode(self, source: str, payload: dict[str, Any]) -> bytes:
        return base64.b64decode(self._one(source, {"op": "encode", "payload": payload})["data"])

    def decode(self, source: str, data: bytes) -> dict[str, Any]:
        r = self._one(source, {"op": "decode", "data": base64.b64encode(data).decode()})
        payload: dict[str, Any] = r["payload"]
        return payload

    def round_trip(self, source: str, payloads: list[dict[str, Any]]) -> RoundTripReport:
        """Encode every payload twice (determinism), decode it, compare canonically.
        A stateful codec runs the payloads in order through one session, twice."""
        problems = validate_source(source)
        if problems:
            msg = "; ".join(p.message for p in problems)
            return RoundTripReport("E_VALIDATION", msg, problems=problems)
        if is_stateful(source):
            from ace.codecs.session import stateful_round_trip

            return stateful_round_trip(self, source, payloads)
        enc = [{"op": "encode", "payload": p} for p in payloads]
        first = self.pool.run(source, enc + enc, self.limits)
        if not first.ok:
            return RoundTripReport(first.error, first.message, [], first.fuel_used, first.seconds)
        a, b = first.results[: len(payloads)], first.results[len(payloads) :]
        dec = [{"op": "decode", "data": r["data"]} for r in a if r["ok"]]
        second = self.pool.run(source, dec, self.limits) if dec else SandboxResult(None)
        if not second.ok:
            return RoundTripReport(second.error, second.message, [], second.fuel_used)
        decoded = iter(second.results)
        cases: list[CaseResult] = []
        for payload, ra, rb in zip(payloads, a, b, strict=True):
            raw = len(canonical(payload))
            if not ra["ok"]:
                cases.append(CaseResult(False, ra["error"], ra["message"], raw))
                continue
            size = len(base64.b64decode(ra["data"]))
            rd = next(decoded)
            if ra["data"] != rb.get("data"):
                cases.append(CaseResult(False, "E_NONDETERMINISTIC", "encodings differ", raw, size))
            elif not rd["ok"]:
                cases.append(CaseResult(False, rd["error"], rd["message"], raw, size))
            elif canonical(rd["payload"]) != canonical(payload):
                cases.append(
                    CaseResult(
                        False, "E_ROUNDTRIP", first_difference(payload, rd["payload"]), raw, size
                    )
                )
            else:
                cases.append(CaseResult(True, raw_bytes=raw, encoded_bytes=size))
        fuel = (first.fuel_used or 0) + (second.fuel_used or 0)
        return RoundTripReport(None, "", cases, fuel, first.seconds + second.seconds)
