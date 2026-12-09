"""Byte accounting: what communication cost, with nothing left out.

Per message, an episode records the raw payload, the framing (envelope, version
header, length) and the encoded body; wire bytes are framing plus body. One-time
costs (a dictionary, protocol setup, negotiation traffic) are kept apart and then
amortized over the messages that used them, so a protocol cannot look cheap by
moving bytes out of its messages. Baseline arms have no one-time costs; evolving
protocols (milestones 4 and 5) will.
"""

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any, Protocol


class _Sent(Protocol):
    raw_bytes: int
    wire_bytes: int
    framing_bytes: int


@dataclass(frozen=True)
class ByteLedger:
    messages: int
    raw: int
    framing: int
    body: int
    dictionary: int = 0
    setup: int = 0
    negotiation: int = 0

    def __post_init__(self) -> None:
        if min(self.messages, self.raw, self.framing, self.body) < 0:
            raise ValueError("byte counts cannot be negative")
        if min(self.dictionary, self.setup, self.negotiation) < 0:
            raise ValueError("byte counts cannot be negative")

    @property
    def wire(self) -> int:
        """Everything the messages put on the wire: framing and body."""
        return self.framing + self.body

    @property
    def one_time(self) -> int:
        return self.dictionary + self.setup + self.negotiation

    @property
    def amortized_total(self) -> int:
        """Wire bytes plus every one-time cost: the full price of the communication."""
        return self.wire + self.one_time

    def per_message(self) -> float | None:
        """Amortized bytes per message; None when nothing was sent."""
        return self.amortized_total / self.messages if self.messages else None

    def __add__(self, other: "ByteLedger") -> "ByteLedger":
        return ByteLedger(
            self.messages + other.messages,
            self.raw + other.raw,
            self.framing + other.framing,
            self.body + other.body,
            self.dictionary + other.dictionary,
            self.setup + other.setup,
            self.negotiation + other.negotiation,
        )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self) | {
            "wire": self.wire,
            "amortized_total": self.amortized_total,
            "per_message": self.per_message(),
        }


EMPTY = ByteLedger(0, 0, 0, 0)


def ledger(
    sent: Iterable[_Sent], *, dictionary: int = 0, setup: int = 0, negotiation: int = 0
) -> ByteLedger:
    """The ledger of a set of messages. Body bytes are wire minus framing, so the
    framing a message reports is always inside its wire bytes."""
    items = list(sent)
    for s in items:
        if not 0 <= s.framing_bytes <= s.wire_bytes:
            raise ValueError("framing bytes must be part of wire bytes")
    return ByteLedger(
        messages=len(items),
        raw=sum(s.raw_bytes for s in items),
        framing=sum(s.framing_bytes for s in items),
        body=sum(s.wire_bytes - s.framing_bytes for s in items),
        dictionary=dictionary,
        setup=setup,
        negotiation=negotiation,
    )
