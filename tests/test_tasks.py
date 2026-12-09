import hashlib
import json
from collections import Counter

import pytest

from ace.tasks import ReferentialGenerator
from ace.tasks.referential import VERSION, as_combo

GEN = ReferentialGenerator()


def test_same_seed_and_version_reproduce_the_task_byte_for_byte() -> None:
    assert GEN.generate(7).digest() == ReferentialGenerator().generate(7).digest()
    assert GEN.generate(7).digest() != GEN.generate(8).digest()


def test_generator_output_is_pinned_to_its_version() -> None:
    """Changing what this version generates must come with a new version string."""
    tasks = "".join(GEN.generate(seed).digest() for seed in range(50))
    assert VERSION == "referential-2"
    assert hashlib.sha256(tasks.encode()).hexdigest() == GOLDEN


GOLDEN = "854d358045da72b0c1da74e300176cc597a8f52f2597cdd92d0dc273d6a5ec5b"


def test_the_task_records_its_generator() -> None:
    task = GEN.generate(3)
    assert (task.family, task.generator_version, task.seed) == ("referential", VERSION, 3)


def test_an_unknown_version_is_refused() -> None:
    with pytest.raises(ValueError, match="referential-2"):
        ReferentialGenerator(version="referential-1")


@pytest.mark.parametrize("seed", range(200))
def test_only_the_sender_sees_the_target(seed: int) -> None:
    task = GEN.generate(seed)
    assert set(task.receiver_view) == {"candidates"}
    receiver = json.dumps(task.receiver_view)
    assert "target" not in receiver
    # every candidate is shown the same way: nothing marks the target
    assert {tuple(sorted(c)) for c in task.receiver_view["candidates"]} == {
        ("color", "id", "shape", "size", "texture")
    }
    target = task.sender_view["target"]
    matches = [c for c in task.receiver_view["candidates"] if as_combo(c) == as_combo(target)]
    assert [c["id"] for c in matches] == [task.answer["id"]]


def test_ids_are_random_and_say_nothing_about_the_target() -> None:
    n = 4000
    tasks = [GEN.generate(seed) for seed in range(n)]
    ids = [c["id"] for t in tasks for c in t.receiver_view["candidates"]]
    assert len(set(ids)) > 0.999 * len(ids)  # 32-bit random labels, not sequences
    positions = Counter(
        [c["id"] for c in t.receiver_view["candidates"]].index(t.answer["id"]) for t in tasks
    )
    for count in positions.values():  # the target is equally likely in each position
        assert abs(count - n / 4) < 4 * (n * 0.25 * 0.75) ** 0.5
    # the answer is not the smallest or largest id more often than chance
    smallest = sum(
        t.answer["id"] == min(c["id"] for c in t.receiver_view["candidates"]) for t in tasks
    )
    assert abs(smallest - n / 4) < 4 * (n * 0.25 * 0.75) ** 0.5


def test_held_out_combinations_never_appear() -> None:
    combos = GEN.combinations()
    held_out = set(combos[::5])
    for seed in range(500):
        task = GEN.generate(seed, exclude=held_out)
        assert not {as_combo(c) for c in task.receiver_view["candidates"]} & held_out
        assert as_combo(task.sender_view["target"]) not in held_out


def test_excluding_too_much_is_refused() -> None:
    with pytest.raises(ValueError, match="excluded"):
        GEN.generate(1, exclude=GEN.combinations()[2:])
