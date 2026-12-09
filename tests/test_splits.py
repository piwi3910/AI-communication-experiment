import pytest

from ace.config import TaskSpec
from ace.tasks.referential import as_combo
from ace.tasks.splits import SplitPlan, Splits, build_splits, content_key, plan_for


def _all(s: Splits) -> list:  # type: ignore[type-arg]
    return [*s.train, *s.validation, *s.final_test._open()]


@pytest.mark.parametrize("family", ["referential", "record"])
@pytest.mark.parametrize("plan_seed", range(25))
def test_splits_never_overlap(family: str, plan_seed: int) -> None:
    s = build_splits(SplitPlan(family, train=60, validation=20, test=20, seed=plan_seed))  # type: ignore[arg-type]
    tasks = _all(s)
    assert len(tasks) == 100
    for attr in (lambda t: t.task.id, lambda t: t.task.seed, lambda t: content_key(t.task)):
        assert len({attr(t) for t in tasks}) == len(tasks)  # no repeats within or across


@pytest.mark.parametrize("plan_seed", range(25))
def test_held_out_combinations_never_reach_training_or_validation(plan_seed: int) -> None:
    s = build_splits(SplitPlan("referential", 80, 20, 20, seed=plan_seed))
    assert len(s.held_out) == round(768 * 0.1)
    for t in [*s.train, *s.validation]:
        seen = {as_combo(c) for c in t.task.receiver_view["candidates"]}
        assert not seen & s.held_out
        assert not t.held_out


def test_the_final_test_measures_held_out_and_in_distribution_targets() -> None:
    s = build_splits(SplitPlan("referential", 40, 10, 20, seed=1))
    test = s.final_test._open()
    held = [t for t in test if t.held_out]
    assert len(held) == 10
    assert all(as_combo(t.task.sender_view["target"]) in s.held_out for t in held)
    assert all(
        as_combo(t.task.sender_view["target"]) not in s.held_out for t in test if not t.held_out
    )
    assert {t.split for t in test} == {"test"}


def test_splits_are_deterministic_from_the_plan() -> None:
    a = build_splits(SplitPlan("referential", 30, 10, 10, seed=4))
    b = build_splits(SplitPlan("referential", 30, 10, 10, seed=4))
    assert [t.task.digest() for t in _all(a)] == [t.task.digest() for t in _all(b)]
    c = build_splits(SplitPlan("referential", 30, 10, 10, seed=5))
    assert [t.task.digest() for t in _all(a)] != [t.task.digest() for t in _all(c)]


def test_the_final_test_is_sealed_in_the_splits() -> None:
    s = build_splits(SplitPlan("record", 5, 5, 5, seed=1))
    assert "final_test" not in repr(s)
    assert repr(s.final_test) == "SealedTestSet(5 tasks)"
    assert not hasattr(s.final_test, "tasks")


def test_plan_comes_from_the_experiment_config() -> None:
    spec = TaskSpec(family="referential", train=10, validation=5, test=5, split_seed=9)
    plan = plan_for(spec)
    assert (plan.train, plan.validation, plan.test, plan.seed) == (10, 5, 5, 9)


def test_invalid_plans_are_refused() -> None:
    with pytest.raises(ValueError):
        SplitPlan("record", 0, 1, 1, seed=1)
