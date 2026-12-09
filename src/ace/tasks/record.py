"""Record reconstruction: the sender sees a structured record, the receiver rebuilds it.

Both sides know the schema (field names and types); only the sender sees the values.
The evaluator scores the reconstruction field by field, so lossless and lossy
communication can be told apart. A record is generated deterministically from the
seed, the schema and the generator version; the schema's hash is part of the task id.
"""

import hashlib
import json
import random
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from ace.tasks.base import Task

FAMILY = "record"
VERSION = "record-1"

Kind = Literal["int", "enum", "bool", "code"]
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


@dataclass(frozen=True)
class FieldSpec:
    name: str
    kind: Kind
    low: int = 0
    high: int = 0
    values: tuple[str, ...] = ()
    length: int = 0

    def __post_init__(self) -> None:
        ok = {
            "int": self.low <= self.high,
            "enum": len(self.values) >= 2 and len(set(self.values)) == len(self.values),
            "bool": True,
            "code": self.length > 0,
        }[self.kind]
        if not ok:
            raise ValueError(f"field {self.name!r}: invalid {self.kind} spec")

    def draw(self, rng: random.Random) -> Any:
        match self.kind:
            case "int":
                return rng.randint(self.low, self.high)
            case "enum":
                return rng.choice(self.values)
            case "bool":
                return rng.random() < 0.5
            case "code":
                return "".join(rng.choice(_CODE_ALPHABET) for _ in range(self.length))

    def describe(self) -> dict[str, Any]:
        """What the receiver is told about this field: its name and type, never a value."""
        d: dict[str, Any] = {"name": self.name, "type": self.kind}
        if self.kind == "int":
            d |= {"min": self.low, "max": self.high}
        elif self.kind == "enum":
            d["values"] = list(self.values)
        elif self.kind == "code":
            d |= {"length": self.length, "alphabet": _CODE_ALPHABET}
        return d


@dataclass(frozen=True)
class RecordSchema:
    name: str
    fields: tuple[FieldSpec, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        names = [f.name for f in self.fields]
        if not names or len(set(names)) != len(names):
            raise ValueError("a schema needs at least one field and unique field names")

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "fields": [f.describe() for f in self.fields]}

    def digest(self) -> str:
        canonical = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


SHIPMENT = RecordSchema(
    "shipment",
    (
        FieldSpec("tracking", "code", length=10),
        FieldSpec("origin", "enum", values=("AMS", "BRU", "CDG", "DXB", "FRA", "LHR", "MAD")),
        FieldSpec("destination", "enum", values=("JFK", "NRT", "SIN", "SYD", "GRU", "YYZ")),
        FieldSpec("weight_kg", "int", low=1, high=30000),
        FieldSpec("pieces", "int", low=1, high=500),
        FieldSpec("priority", "enum", values=("economy", "standard", "express")),
        FieldSpec("hazardous", "bool"),
        FieldSpec("insured", "bool"),
    ),
)


@dataclass(frozen=True)
class RecordGenerator:
    schema: RecordSchema = SHIPMENT
    version: str = VERSION

    def __post_init__(self) -> None:
        if self.version != VERSION:
            raise ValueError(f"this code generates {VERSION}, not {self.version}")

    def generate(self, seed: int) -> Task:
        schema_hash = self.schema.digest()
        rng = random.Random(f"{self.version}:{schema_hash}:{seed}")
        record = {f.name: f.draw(rng) for f in self.schema.fields}
        described = self.schema.describe()
        return Task(
            id=f"{FAMILY}:{self.version}:{schema_hash[:12]}:{seed}",
            family=FAMILY,
            generator_version=self.version,
            seed=seed,
            sender_view={"schema": described, "record": record},
            receiver_view={"schema": described},
            answer={"record": record},
        )
