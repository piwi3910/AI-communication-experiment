"""Token, latency and cost metrics: provenance kept apart, missing never zero."""

import uuid
from pathlib import Path
from typing import Any

import pytest

from ace.agents import FileMemoryStore
from ace.config import Arm, ExperimentConfig, load_config, parse_config
from ace.episode import EpisodeResult, run_episode
from ace.matched import entries_for, percentiles, run_matched
from ace.models import ChatMessage, MockAdapter, ToolCall, ToolSpec
from ace.models.base import CallRecord, Completion, Usage
from ace.recording import _model_metrics
from ace.store import FileStore

MOCK = Path(__file__).parent.parent / "examples" / "mock-episode.yaml"


class ProviderLike:
    """Reports usage the way a gateway does: provider counts, no reasoning count."""

    def __init__(self, reply: ChatMessage) -> None:
        self.replies = [reply, ChatMessage("assistant", "done")]

    async def complete(
        self,
        messages: list[ChatMessage],
        tools: list[ToolSpec] | None = None,
        *,
        seed: int | None = None,
    ) -> Completion:
        return Completion(
            self.replies.pop(0),
            Usage("provider_reported", input_tokens=100, output_tokens=20),
            CallRecord("fake", "m", "m", None, 0.0, 64, seed, 0.25, retries=1),
        )


def config(**models: Any) -> ExperimentConfig:
    data = load_config(MOCK).resolved()
    data["models"]["mock"] |= models
    return parse_config(data)


async def _episode(tmp: Path, cfg: ExperimentConfig) -> EpisodeResult:
    from ace.tasks import ReferentialGenerator

    task = ReferentialGenerator().generate(1)
    text = "the " + " ".join(task.sender_view["target"].values())
    sender = ProviderLike(
        ChatMessage("assistant", None, (ToolCall("s", "send_message", {"text": text}),))
    )
    receiver = MockAdapter.scripted(
        [
            ChatMessage("assistant", None, (ToolCall("r", "choose", {"id": task.answer["id"]}),)),
            ChatMessage("assistant", "ok"),
        ]
    )
    return await run_episode(
        cfg,
        arm=Arm.A,
        seed=1,
        store=FileStore(tmp / "a"),
        memory=FileMemoryStore(tmp / "m"),
        experiment_id="exp",
        task=task,
        adapters={"sender": sender, "receiver": receiver},  # type: ignore[dict-item]
    )


def _by_name(metrics: list[Any]) -> dict[str, Any]:
    return {m.name: m for m in metrics}


async def test_provider_counts_and_estimates_are_distinct_metrics(tmp_path: Path) -> None:
    r = await _episode(tmp_path, config())
    got = _by_name(_model_metrics(uuid.uuid4(), uuid.uuid4(), r, config()))
    assert got["tokens.provider.sender.input"].value == 100  # one call: sending ends its turn
    assert got["tokens.provider.sender.input"].provenance == "provider_reported"
    assert got["tokens.estimated.receiver.input"].provenance == "estimated"
    assert not any(n.startswith("tokens.estimated.sender") for n in got)
    assert not any(n.startswith("tokens.provider.receiver") for n in got)


async def test_unavailable_metrics_are_missing_never_zero(tmp_path: Path) -> None:
    r = await _episode(tmp_path, config())
    got = _by_name(_model_metrics(uuid.uuid4(), uuid.uuid4(), r, config()))
    for name in (
        "tokens.provider.sender.reasoning",
        "tokens.estimated.receiver.reasoning",
        "cost.sender",
        "cost.receiver",
    ):
        assert (got[name].value, got[name].provenance) == (None, "missing"), name
    assert got["model.sender.retries"].value == 1
    assert got["latency.sender.model_seconds"].value == pytest.approx(0.25)


async def test_cost_is_computed_only_from_provider_counts_and_prices(tmp_path: Path) -> None:
    cfg = config(price_per_million_input=1.0, price_per_million_output=4.0)
    r = await _episode(tmp_path, cfg)
    got = _by_name(_model_metrics(uuid.uuid4(), uuid.uuid4(), r, cfg))
    assert got["cost.sender"].value == pytest.approx((100 * 1.0 + 20 * 4.0) / 1e6)
    assert got["cost.sender"].provenance == "estimated"
    assert got["cost.receiver"].value is None  # estimated tokens are never priced


def test_percentiles_use_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]
    assert percentiles(values) == {"p50": 50.0, "p95": 95.0, "p99": 99.0}
    assert percentiles([3.0]) == {"p50": 3.0, "p95": 3.0, "p99": 3.0}
    assert percentiles([]) == {"p50": None, "p95": None, "p99": None}


async def test_latency_percentiles_are_reported_per_arm(tmp_path: Path) -> None:
    cfg = load_config(MOCK.parent / "mock-baselines.yaml")
    result = await run_matched(
        entries_for(cfg),
        store=FileStore(tmp_path / "a"),
        memory=FileMemoryStore(tmp_path / "m"),
        limit=4,
    )
    for row in result.report():
        for which in ("episode", "model"):
            p = row["latency_seconds"][which]
            assert p["p50"] is not None and p["p50"] <= p["p95"] <= p["p99"]


async def test_arm_c_records_codec_cpu_and_memory(tmp_path: Path) -> None:
    r = await run_episode(
        load_config(MOCK),
        arm=Arm.C,
        seed=1,
        store=FileStore(tmp_path / "a"),
        memory=FileMemoryStore(tmp_path / "m"),
        experiment_id="exp",
    )
    (m,) = r.messages
    assert m.codec_cpu_seconds is not None and m.codec_cpu_seconds >= 0
    assert m.codec_peak_bytes is not None and m.codec_peak_bytes > 0
