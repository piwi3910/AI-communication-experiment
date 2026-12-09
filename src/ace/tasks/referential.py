"""Referential games: the sender sees a target object, the receiver picks it out.

The sender's view is the target's attributes. The receiver's view is the target
and its distractors, shuffled, each under a random id. Ids are drawn from the
task's own random stream, so they say nothing about which candidate is the target
or where it sits.

Held-out attribute combinations can be excluded: an excluded combination is never
a target or a distractor, so a training split built with ``exclude`` never shows it.
"""

import random
from collections.abc import Collection
from dataclasses import dataclass, field
from itertools import product

from ace.tasks.base import Task

FAMILY = "referential"
VERSION = "referential-2"

ATTRIBUTES: dict[str, tuple[str, ...]] = {
    "color": ("red", "green", "blue", "yellow", "purple", "orange", "black", "white"),
    "shape": ("circle", "square", "triangle", "star", "hexagon", "diamond", "cross", "heart"),
    "size": ("small", "medium", "large"),
    "texture": ("smooth", "striped", "dotted", "checked"),
}

Combo = tuple[str, ...]
"""Attribute values in ``ATTRIBUTES`` order, e.g. ("red", "star", "small", "dotted")."""


def as_object(combo: Combo) -> dict[str, str]:
    return dict(zip(ATTRIBUTES, combo, strict=True))


def as_combo(obj: dict[str, str]) -> Combo:
    return tuple(obj[k] for k in ATTRIBUTES)


@dataclass(frozen=True)
class ReferentialGenerator:
    n_candidates: int = 4
    version: str = field(default=VERSION)

    def __post_init__(self) -> None:
        if self.version != VERSION:
            raise ValueError(f"this code generates {VERSION}, not {self.version}")
        if not 2 <= self.n_candidates <= 16:
            raise ValueError("n_candidates must be between 2 and 16")

    @staticmethod
    def combinations() -> list[Combo]:
        return list(product(*ATTRIBUTES.values()))

    def generate(
        self,
        seed: int,
        *,
        exclude: Collection[Combo] = (),
        targets: Collection[Combo] | None = None,
    ) -> Task:
        """Build one task. ``exclude`` keeps combinations out entirely; ``targets``,
        if given, restricts which combinations may be the target (distractors are then
        drawn from the remaining allowed combinations)."""
        rng = random.Random(f"{self.version}:{self.n_candidates}:{seed}")
        excluded = set(exclude)
        allowed = [c for c in self.combinations() if c not in excluded]
        if len(allowed) < self.n_candidates:
            raise ValueError("too many combinations excluded to build a task")
        if targets is None:
            chosen = rng.sample(allowed, self.n_candidates)
        else:
            pool = sorted(set(targets) - excluded)
            if not pool:
                raise ValueError("no allowed target combinations")
            target = rng.choice(pool)
            others = [c for c in allowed if c != target]
            chosen = [target, *rng.sample(others, self.n_candidates - 1)]
        target = chosen[0]
        rng.shuffle(chosen)
        ids: list[str] = []
        while len(ids) < len(chosen):
            label = f"obj-{rng.getrandbits(32):08x}"
            if label not in ids:
                ids.append(label)
        candidates = [{"id": i, **as_object(c)} for i, c in zip(ids, chosen, strict=True)]
        return Task(
            id=f"{FAMILY}:{self.version}:{self.n_candidates}:{seed}",
            family=FAMILY,
            generator_version=self.version,
            seed=seed,
            sender_view={"target": as_object(target), "n_candidates": self.n_candidates},
            receiver_view={"candidates": candidates},
            answer={"id": ids[chosen.index(target)]},
        )
