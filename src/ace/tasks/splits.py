"""Training, private validation and final test task sets.

``build_splits`` derives every split from one plan seed, deterministically:

- **Held-out combinations** (referential only): a fraction of attribute
  combinations is drawn once. Training and validation tasks never contain them,
  as target or distractor.
- **Final test** mixes compositional generalization (targets drawn from the
  held-out combinations) with in-distribution tasks.
- **No overlap:** a task's content key (for referential games, the target and the
  candidate set, ignoring ids; for records, the record) is never reused across or
  within splits.

The final test set is not handed out with the others: ``Splits.final_test`` is
sealed and opens only for the evaluator, once the run is frozen
(``ace.evaluator.final_test``).
"""

import hashlib
import json
import random
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Literal

from ace.tasks.base import Task
from ace.tasks.record import RecordGenerator
from ace.tasks.referential import Combo, ReferentialGenerator, as_combo

if TYPE_CHECKING:
    from ace.config import TaskSpec

SplitName = Literal["train", "validation", "test"]


@dataclass(frozen=True)
class SplitPlan:
    family: Literal["referential", "record"]
    train: int
    validation: int
    test: int
    seed: int
    held_out_fraction: float = 0.1
    held_out_share_of_test: float = 0.5

    def __post_init__(self) -> None:
        if min(self.train, self.validation, self.test) <= 0:
            raise ValueError("every split needs at least one task")
        if not 0 <= self.held_out_fraction < 1 or not 0 <= self.held_out_share_of_test <= 1:
            raise ValueError("fractions must be in [0, 1)")


@dataclass(frozen=True)
class SplitTask:
    split: SplitName
    held_out: bool
    task: Task


class SealedTestSet:
    """The final test tasks, closed until the evaluator opens them for a frozen run."""

    def __init__(self, tasks: list[SplitTask]) -> None:
        self.__tasks = tasks

    def __len__(self) -> int:
        return len(self.__tasks)

    def __repr__(self) -> str:
        return f"SealedTestSet({len(self.__tasks)} tasks)"

    def _open(self) -> list[SplitTask]:
        return list(self.__tasks)


@dataclass(frozen=True)
class Splits:
    plan: SplitPlan
    held_out: frozenset[Combo]
    train: list[SplitTask]
    validation: list[SplitTask]
    final_test: SealedTestSet = field(repr=False)


def content_key(task: Task) -> str:
    if task.family == "referential":
        cands = sorted(as_combo(c) for c in task.receiver_view["candidates"])
        key: object = [as_combo(task.sender_view["target"]), cands]
    else:
        key = task.answer["record"]
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def _seeds(plan_seed: int, split: SplitName) -> Iterator[int]:
    i = 0
    while True:
        h = hashlib.sha256(f"{plan_seed}:{split}:{i}".encode()).digest()
        yield int.from_bytes(h[:6], "big")
        i += 1


def build_splits(plan: SplitPlan) -> Splits:
    rng = random.Random(f"splits:{plan.seed}")
    used: set[str] = set()
    held_out: frozenset[Combo] = frozenset()
    if plan.family == "referential":
        ref = ReferentialGenerator()
        combos = ref.combinations()
        held_out = frozenset(rng.sample(combos, round(len(combos) * plan.held_out_fraction)))
        make_in: Callable[[int], Task] = partial(ref.generate, exclude=held_out)
        make_out: Callable[[int], Task] = partial(ref.generate, targets=held_out)
    else:
        make_in = make_out = RecordGenerator().generate

    def take(split: SplitName, n: int, n_held_out: int = 0) -> list[SplitTask]:
        out: list[SplitTask] = []
        seeds = _seeds(plan.seed, split)
        tries = 0
        while len(out) < n:
            tries += 1
            if tries > 50 * n + 1000:
                raise ValueError(f"could not build {n} distinct {split} tasks")
            ho = len(out) < n_held_out
            task = (make_out if ho else make_in)(next(seeds))
            key = content_key(task)
            if key in used:
                continue
            used.add(key)
            out.append(SplitTask(split, ho, task))
        return out

    train = take("train", plan.train)
    validation = take("validation", plan.validation)
    n_ho = round(plan.test * plan.held_out_share_of_test) if held_out else 0
    test = take("test", plan.test, n_ho)
    return Splits(plan, held_out, train, validation, SealedTestSet(test))


def plan_for(spec: "TaskSpec") -> SplitPlan:
    """The split plan an experiment config describes."""
    return SplitPlan(
        family=spec.family,
        train=spec.train,
        validation=spec.validation,
        test=spec.test,
        seed=spec.split_seed,
        held_out_fraction=spec.held_out_fraction,
    )
