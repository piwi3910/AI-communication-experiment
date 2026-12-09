"""Robustness probes: what happens to a protocol when the channel or the receiver
is not what the sender expects.

A probe changes only what reaches the receiver; the sender, its message and every
byte count stay as recorded, so a probed episode pairs with its clean twin (same
task, seed and arm) and the difference is the probe's effect.

- ``corrupt``: flip ``max(1, round(rate * n))`` bytes of what is transmitted, at
  positions drawn from the episode's seed. Text arms (A, B, D) corrupt the UTF-8
  text and the receiver reads it with replacement characters; arm C corrupts the
  whole frame (header included); arms E and F corrupt the codec's body, keeping the
  version tag, and decode it in the sandbox.
- ``version_mismatch``: the receiver runs another version of the protocol. Arm C's
  receiver expects another serialization (msgpack and CBOR swap, JSON reads as
  msgpack); arms E and F decode with the previous version (the sender's parent, or
  the reference codec). Text arms have no protocol version and are not probed.

A message the receiver cannot decode reaches it as ``{"undecodable": <error>}``:
the failure is counted (``probe.undecodable``), never hidden.
"""

import random
from dataclasses import dataclass
from typing import Literal

from ace.config import Arm

ProbeKind = Literal["corrupt", "version_mismatch"]
VERSIONED = (Arm.C, Arm.E, Arm.F, Arm.G)


@dataclass(frozen=True)
class Probe:
    kind: ProbeKind
    rate: float = 0.0

    def __post_init__(self) -> None:
        if self.kind not in ("corrupt", "version_mismatch"):
            raise ValueError(f"unknown probe {self.kind!r}")
        if self.kind == "corrupt" and not 0 < self.rate <= 1:
            raise ValueError("a corrupt probe needs 0 < rate <= 1")

    @property
    def name(self) -> str:
        return f"corrupt-{self.rate:g}" if self.kind == "corrupt" else "version-mismatch"

    def applies_to(self, arm: Arm) -> bool:
        if arm is Arm.CONTROL:
            return False
        return self.kind == "corrupt" or arm in VERSIONED

    def as_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "rate": self.rate, "name": self.name}

    @classmethod
    def parse(cls, text: str) -> "Probe":
        """``corrupt:0.05`` or ``version_mismatch``."""
        kind, _, rate = text.partition(":")
        kind = kind.replace("-", "_")
        return cls(kind, float(rate) if rate else 0.0)  # type: ignore[arg-type]


def corrupt(data: bytes, rate: float, seed: object) -> bytes:
    """Flip ``max(1, round(rate * len(data)))`` distinct bytes, each XORed with a
    nonzero mask, at positions drawn from ``seed``: deterministic per episode."""
    if not data:
        return data
    rng = random.Random(f"corrupt:{seed}")
    n = min(len(data), max(1, round(rate * len(data))))
    out = bytearray(data)
    for i in rng.sample(range(len(data)), n):
        out[i] ^= rng.randrange(1, 256)
    return bytes(out)


def other_codec_id(codec_id: int) -> int:
    """The serialization a mismatched arm C receiver expects instead."""
    from ace.codecs.fixed import CODEC_IDS

    swap = {
        CODEC_IDS["msgpack"]: CODEC_IDS["cbor"],
        CODEC_IDS["cbor"]: CODEC_IDS["msgpack"],
        CODEC_IDS["json"]: CODEC_IDS["msgpack"],
    }
    return swap[codec_id]
