"""The observer: a third agent that tries to read a protocol from transcripts.

It plays like a receiver that never shared the protocol. It is shown example
messages from one run, each with what its sender was describing, then a new
message from the same run and the receiver's view of that task, and must act as
the receiver would (choose a candidate, or rebuild the record). The evaluator
scores it like a receiver.

What it may see (the *permitted transcripts*):

- for each example: the message as transmitted (text for arms A, B and D; the wire
  bytes in hex for arms C, E and F) and the example task's payload (the sender's
  ``target`` or ``record``, exactly what the sender was asked to convey);
- for the message under test: the message and the receiver's view of its task.

It never sees the tested task's sender view, its answer, any score or evaluation,
or another run's messages. ``observer_input`` is the only thing that reaches it.

Observer accuracy is reported per arm next to the arm's own receiver: English (A)
should be easy to read, a fixed serialization (C) readable once its format is
seen, and an evolved protocol (E, F) only as readable as its structure is regular.
"""

import json
from dataclasses import dataclass
from typing import Any

from ace.episode import PAYLOAD_KEY

PROMPT = {
    "referential": (
        "You are an observer. Two agents talk through a protocol you were not told. You "
        "see example messages from them, each with what its sender was describing. Work "
        "out how the messages encode meaning, then read the new message (`message`) and "
        "call choose with the id of the candidate it describes."
    ),
    "record": (
        "You are an observer. Two agents talk through a protocol you were not told. You "
        "see example messages from them, each with the record its sender was describing. "
        "Work out how the messages encode records, then read the new message (`message`) "
        "and call submit_record with the record it encodes, typed as the schema says."
    ),
}


@dataclass(frozen=True)
class Example:
    message: str
    meaning: dict[str, Any]


def observable(content: bytes, codec: str) -> str:
    """A message as an eavesdropper sees it: text for text arms, hex otherwise."""
    if codec == "text":
        return content.decode("utf-8", errors="replace")
    return "hex:" + content.hex()


def meaning(family: str, sender_view: dict[str, Any]) -> dict[str, Any]:
    """What an example's sender was asked to convey: its view's payload."""
    key = PAYLOAD_KEY[family]
    return {key: sender_view[key]}


def observer_input(examples: list[Example], message: str, receiver_view: dict[str, Any]) -> str:
    """Everything the observer is given for one tested message."""
    return json.dumps(
        {
            "examples": [{"message": e.message, "meaning": e.meaning} for e in examples],
            **receiver_view,
            "message": message,
        },
        sort_keys=True,
    )
