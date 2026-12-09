"""The run budget: a matched run never spends past its tokens, time or cost."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from ace.agents import FileMemoryStore
from ace.budget import RunMeter
from ace.config import ConfigError, load_config, parse_config
from ace.matched import entries_for, run_matched
from ace.store import FileStore

BASELINES = Path(__file__).parents[1] / "examples" / "mock-baselines.yaml"
QWEN = Path(__file__).parents[1] / "examples" / "baseline-qwen.yaml"


def config(tokens: int, seconds: float = 60) -> Any:
    data = load_config(BASELINES).resolved()
    data["budgets"]["tokens"] = tokens
    data["budgets"]["wall_clock_seconds"] = seconds
    return parse_config(data)


def matched(cfg: Any, tmp_path: Path) -> Any:
    return asyncio.run(
        run_matched(
            entries_for(cfg),
            store=FileStore(tmp_path / "a"),
            memory=FileMemoryStore(tmp_path / "m"),
        )
    )


def test_a_run_stops_before_it_would_overspend_and_says_why(tmp_path: Path) -> None:
    full = matched(config(10**7), tmp_path / "full")
    per_run = full.budget["spent"]["tokens"]
    assert full.budget["stop_reason"] is None
    limit = per_run // 2
    half = matched(config(limit), tmp_path / "half")
    assert half.budget["stop_reason"] and "budget" in half.budget["stop_reason"]
    assert half.budget["spent"]["tokens"] <= limit
    groups = len(half.outcomes) / len(half.labels)
    assert groups == int(groups) and 0 < groups < len(full.outcomes) / len(full.labels)
    assert all(len(v) == len(half.labels) for v in half.paired().values())  # whole pairs only


def test_each_episode_is_capped_by_its_share_of_what_remains() -> None:
    meter = RunMeter(config(1000))
    meter.start()
    cap = meter.episode_cap(4)
    assert cap.tokens == 1000 // 8
    meter.spent.tokens = 900
    assert meter.episode_cap(1).tokens == 50


def test_mock_cost_is_missing_not_zero(tmp_path: Path) -> None:
    r = matched(config(10**7), tmp_path)
    assert r.budget["spent"]["cost"] is None and r.budget["limits"]["cost"] is None


def test_a_cost_budget_needs_prices_and_is_enforced() -> None:
    data = load_config(QWEN).resolved()
    data["budgets"]["cost"] = 1.0
    with pytest.raises(ConfigError, match="needs prices"):
        parse_config(data)
    data["models"]["qwen"] |= {"price_per_million_input": 0.5, "price_per_million_output": 2.0}
    meter = RunMeter(parse_config(data))
    meter.start()
    meter.spent.cost = 1.0
    assert not meter.can_afford(4, None) and meter.stop_reason == "budget exhausted"
