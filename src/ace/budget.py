"""The run budget: tokens, wall clock and (optionally) cost, across a whole run.

``RunMeter`` charges every finished episode. Before each episode it gives the
episode a cap: its share of what remains, so a run cannot spend past its budget by
more than one model call (an agent checks its token cap after each completion).
Tokens count whatever was used, provider-reported or estimated; the split is
kept separately in each episode's metrics. Cost is charged only from configured
list prices; an unpriced model makes cost missing, and a cost budget then refuses
to start (config validation).
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ace.agents.runtime import AgentResult, Budget
from ace.config import ExperimentConfig


@dataclass
class Spent:
    tokens: int = 0
    seconds: float = 0.0
    cost: float | None = 0.0
    episodes: int = 0


def _agent_tokens(agent: AgentResult | None) -> tuple[int, int | None, int | None]:
    """All tokens used (estimates included), and provider-or-estimated in/out."""
    if agent is None:
        return 0, 0, 0
    total = agent.tokens_used
    ins = [c.usage.input_tokens for c in agent.completions]
    outs = [c.usage.output_tokens for c in agent.completions]
    tin = None if any(v is None for v in ins) else sum(v for v in ins if v is not None)
    tout = None if any(v is None for v in outs) else sum(v for v in outs if v is not None)
    return total, tin, tout


@dataclass
class RunMeter:
    config: ExperimentConfig
    clock: Callable[[], float] = time.monotonic
    spent: Spent = field(default_factory=Spent)
    started: float | None = None
    stop_reason: str | None = None

    def start(self) -> None:
        self.started = self.clock()

    def elapsed(self) -> float:
        return 0.0 if self.started is None else self.clock() - self.started

    def charge(self, result: Any) -> None:
        """Charge one finished episode (an ``EpisodeResult``)."""
        self.spent.episodes += 1
        for role, agent in (("sender", result.sender), ("receiver", result.receiver)):
            total, tin, tout = _agent_tokens(agent)
            self.spent.tokens += total
            if agent is None or self.spent.cost is None:
                continue
            endpoint = self.config.models[getattr(self.config.roles, role)]
            pin, pout = endpoint.price_per_million_input, endpoint.price_per_million_output
            if endpoint.kind == "mock" or pin is None or pout is None:
                self.spent.cost = None  # no price: cost is missing, not zero
                continue
            if tin is None or tout is None:  # unreported counts cannot be priced
                self.spent.cost = None
                continue
            self.spent.cost += (tin * pin + tout * pout) / 1e6
        self.spent.seconds = self.elapsed()

    def remaining(self) -> tuple[int, float, float | None]:
        b = self.config.budgets
        cost = None if b.cost is None or self.spent.cost is None else b.cost - self.spent.cost
        return b.tokens - self.spent.tokens, b.wall_clock_seconds - self.elapsed(), cost

    def can_afford(self, group: int, per_episode: Spent | None) -> bool:
        """Before a group of ``group`` episodes (one task under every arm): is there
        room for it, judged by the most expensive group so far? Sets stop_reason."""
        tokens, seconds, cost = self.remaining()
        if tokens <= 0 or seconds <= 0 or (cost is not None and cost <= 0):
            self.stop_reason = "budget exhausted"
        elif per_episode is not None:
            if per_episode.tokens * group > tokens:
                self.stop_reason = "token budget would be exceeded by the next task"
            elif per_episode.seconds * group > seconds:
                self.stop_reason = "time budget would be exceeded by the next task"
            elif cost is not None and (per_episode.cost or 0) * group > cost:
                self.stop_reason = "cost budget would be exceeded by the next task"
        return self.stop_reason is None

    def episode_cap(self, episodes_left_in_group: int) -> Budget:
        """Per-agent cap for the next episode: half its share of what remains, and
        never more than half the run budget."""
        b = self.config.budgets
        tokens, seconds, _ = self.remaining()
        share = max(episodes_left_in_group, 1)
        return Budget(
            tokens=max(1, min(b.tokens // 2, tokens // (2 * share))),
            seconds=max(0.001, min(b.wall_clock_seconds / 2, seconds / (2 * share))),
        )

    def report(self) -> dict[str, Any]:
        b = self.config.budgets
        return {
            "limits": {
                "tokens": b.tokens,
                "wall_clock_seconds": b.wall_clock_seconds,
                "cost": b.cost,
            },
            "spent": {
                "tokens": self.spent.tokens,
                "wall_clock_seconds": round(self.elapsed(), 3),
                "cost": self.spent.cost,
                "episodes": self.spent.episodes,
            },
            "stop_reason": self.stop_reason,
        }
