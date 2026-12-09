"""The task every generator produces."""

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class Task:
    id: str
    family: str
    generator_version: str
    seed: int
    sender_view: dict[str, Any]
    receiver_view: dict[str, Any]
    answer: dict[str, Any]

    def digest(self) -> str:
        """SHA-256 over the canonical JSON of the whole task, for replay checks."""
        canonical = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()
