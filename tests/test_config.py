import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from ace.config import Arm, ConfigError, load_config, new_experiment, new_run, parse_config

EXAMPLES = Path(__file__).parent.parent / "examples"


def _mock() -> dict[str, Any]:
    data = yaml.safe_load((EXAMPLES / "mock-episode.yaml").read_text())
    assert isinstance(data, dict)
    return data


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("*.yaml")), ids=lambda p: p.name)
def test_every_example_config_is_valid(path: Path) -> None:
    load_config(path)


def test_examples_cover_mock_episode_and_a_baseline() -> None:
    names = {p.name for p in EXAMPLES.glob("*.yaml")}
    assert {"mock-episode.yaml", "baseline-qwen.yaml"} <= names


def test_an_invalid_field_is_named_in_the_error() -> None:
    data = _mock()
    data["budgets"]["tokens"] = -5
    with pytest.raises(ConfigError, match=r"budgets\.tokens"):
        parse_config(data)


def test_an_unknown_field_is_an_error_not_ignored() -> None:
    data = _mock()
    data["budgets"]["tokns"] = 5
    with pytest.raises(ConfigError, match=r"budgets\.tokns"):
        parse_config(data)


@pytest.mark.parametrize(
    "budget", ["tokens", "wall_clock_seconds", "storage_bytes", "compute_seconds"]
)
def test_every_budget_is_required(budget: str) -> None:
    data = _mock()
    del data["budgets"][budget]
    with pytest.raises(ConfigError, match=rf"budgets\.{budget}"):
        parse_config(data)


def test_roles_must_name_a_configured_model() -> None:
    data = _mock()
    data["roles"]["receiver"] = "nope"
    with pytest.raises(ConfigError, match=r"roles\.receiver"):
        parse_config(data)


def test_hash_is_stable_and_changes_with_content() -> None:
    a = parse_config(_mock())
    b = parse_config(copy.deepcopy(_mock()))
    assert a.config_hash() == b.config_hash()
    changed = _mock()
    changed["seeds"] = [2]
    assert parse_config(changed).config_hash() != a.config_hash()


def test_defaults_are_part_of_the_hashed_resolved_config() -> None:
    config = parse_config(_mock())
    assert config.resolved()["promotion"]["accuracy_tolerance"] == 0.01


def test_run_carries_the_resolved_config_hash() -> None:
    config = parse_config(_mock())
    experiment = new_experiment(config)
    run = new_run(experiment, config, Arm.A, seed=1)
    assert experiment.config == config.resolved()
    assert experiment.config_hash == run.config_hash == config.config_hash()
    assert run.idempotency_key == f"{config.config_hash()}:A:1"
