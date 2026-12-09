"""Matched-arm runs: several arms on identical tasks, models, budgets and seeds.

Each arm (or arm variant, such as arm C with and without compression) is an
``ArmEntry`` with its own config. A matched run refuses to start unless every entry
agrees on the task spec, models, roles, budgets and seeds; only an arm's own
settings may differ. Every entry then runs every task of the chosen split under
every seed, so results pair up per (task, seed) for comparison.

The final test split is never run here: it is opened only by the evaluator for a
frozen run (``ace.evaluator.final_test``).
"""

import math
import statistics
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ace.accounting import ledger
from ace.agents import FileMemoryStore
from ace.budget import RunMeter, Spent
from ace.codecs.runner import CodecRunner
from ace.codecs.session import Protocol, ProtocolSession
from ace.config import Arm, ExperimentConfig, parse_config
from ace.episode import CODEC_ARMS, SUPPORTED_ARMS, EpisodeResult, run_episode
from ace.probes import Probe
from ace.store import ArtifactStore
from ace.tasks.splits import SplitTask, build_splits, plan_for

MATCHED_FIELDS = ("task", "models", "roles", "budgets", "seeds")


class MismatchError(ValueError):
    """Arms would not be compared on equal terms."""


@dataclass(frozen=True)
class ArmEntry:
    label: str
    arm: Arm
    config: ExperimentConfig
    protocol: Protocol | None = None
    """Arms E and F: the protocol version the arm communicates with."""


def entries_for(
    config: ExperimentConfig,
    *,
    c_variants: bool = True,
    protocols: dict[Arm, Protocol] | None = None,
) -> list[ArmEntry]:
    """One entry per configured arm. Arm C, if present, runs both with and without
    compression (on small payloads compression can cost bytes; the strongest fixed
    baseline must be in the comparison). Arms E and F take their protocol from
    ``protocols``."""
    protocols = protocols or {}
    entries: list[ArmEntry] = []
    for arm in config.arms:
        if arm is Arm.C and c_variants:
            for compression in ("none", "zstd"):
                data = config.resolved()
                data["arm_settings"]["C"]["compression"] = compression
                variant = parse_config(data)
                name = config.arm_settings.C.codec + ("+zstd" if compression == "zstd" else "")
                entries.append(ArmEntry(f"C:{name}", arm, variant))
        else:
            entries.append(ArmEntry(str(arm), arm, config, protocols.get(arm)))
    return entries


def check_matched(entries: list[ArmEntry]) -> None:
    if not entries:
        raise MismatchError("no arms to run")
    labels = [e.label for e in entries]
    if len(set(labels)) != len(labels):
        raise MismatchError(f"arm labels repeat: {labels}")
    unsupported = [e.label for e in entries if e.arm not in SUPPORTED_ARMS]
    if unsupported:
        raise MismatchError(f"arms not available yet: {', '.join(unsupported)}")
    for e in entries:
        if (e.arm in CODEC_ARMS) != (e.protocol is not None):
            raise MismatchError(f"arm {e.label}: arms E, F and G, and only they, need a protocol")
        if e.arm in (Arm.E, Arm.G) and e.protocol is not None and e.protocol.stateful:
            raise MismatchError(f"arm {e.label}: arms E and G evolve stateless codecs only")
    ref = entries[0]
    ref_data = ref.config.resolved()
    for e in entries[1:]:
        data = e.config.resolved()
        differ = [f for f in MATCHED_FIELDS if data[f] != ref_data[f]]
        if differ:
            raise MismatchError(
                f"arm {e.label} differs from {ref.label} in {', '.join(differ)}: "
                "a matched run needs identical tasks, models, budgets and seeds"
            )


@dataclass(frozen=True)
class Outcome:
    label: str
    arm: str
    task_id: str
    seed: int
    success: bool
    accuracy: float
    messages: int
    raw_bytes: int
    wire_bytes: int
    framing_bytes: int
    amortized_bytes: int
    rejected_sends: int
    seconds: float
    model_seconds: float
    model_retries: int
    episode_id: str


def percentiles(values: list[float]) -> dict[str, float | None]:
    """p50, p95 and p99 by the nearest-rank method; None when there are no values."""
    if not values:
        return {"p50": None, "p95": None, "p99": None}
    ordered = sorted(values)
    n = len(ordered)
    return {f"p{p}": ordered[max(0, math.ceil(p / 100 * n) - 1)] for p in (50, 95, 99)}


def outcome_of(label: str, r: EpisodeResult) -> Outcome:
    bytes_ = ledger(r.messages, **r.one_time)
    calls = [c for a in (r.sender, r.receiver) if a is not None for c in a.completions]
    return Outcome(
        label=label,
        arm=str(r.arm),
        task_id=r.task.id,
        seed=r.seed,
        success=r.success,
        accuracy=r.score.accuracy,
        messages=len(r.messages),
        raw_bytes=bytes_.raw,
        wire_bytes=bytes_.wire,
        framing_bytes=bytes_.framing,
        amortized_bytes=bytes_.amortized_total,
        rejected_sends=len(r.rejected),
        seconds=r.seconds,
        model_seconds=sum(c.record.latency_seconds for c in calls),
        model_retries=sum(c.record.retries for c in calls),
        episode_id=r.episode_id,
    )


@dataclass
class MatchedResult:
    labels: list[str]
    split: str
    outcomes: list[Outcome] = field(default_factory=list)
    budget: dict[str, Any] = field(default_factory=dict)
    """The run meter's report: limits, spend, and why the run stopped early, if it did."""

    def paired(self) -> dict[tuple[str, int], dict[str, Outcome]]:
        """Outcomes per (task, seed), keyed by arm label. Every key has every arm."""
        pairs: dict[tuple[str, int], dict[str, Outcome]] = {}
        for o in self.outcomes:
            pairs.setdefault((o.task_id, o.seed), {})[o.label] = o
        return pairs

    def report(self, reference: str | None = None) -> list[dict[str, Any]]:
        """Per arm: accuracy next to the control arm's, bytes, and a paired
        comparison with ``reference`` (default: arm A if run, else the first arm)."""
        pairs = self.paired()
        ref = reference or ("A" if "A" in self.labels else self.labels[0])
        control = "control" if "control" in self.labels else None
        rows = []
        for label in self.labels:
            mine = [p[label] for p in pairs.values()]
            row: dict[str, Any] = {
                "arm": label,
                "episodes": len(mine),
                "accuracy": statistics.fmean(o.accuracy for o in mine),
                "success_rate": statistics.fmean(o.success for o in mine),
                "control_accuracy": (
                    statistics.fmean(p[control].accuracy for p in pairs.values())
                    if control
                    else None
                ),
                "mean_raw_bytes": statistics.fmean(o.raw_bytes for o in mine),
                "mean_wire_bytes": statistics.fmean(o.wire_bytes for o in mine),
                "mean_framing_bytes": statistics.fmean(o.framing_bytes for o in mine),
                "mean_amortized_bytes": statistics.fmean(o.amortized_bytes for o in mine),
                "rejected_sends": sum(o.rejected_sends for o in mine),
                "model_retries": sum(o.model_retries for o in mine),
                "latency_seconds": {
                    "episode": percentiles([o.seconds for o in mine]),
                    "model": percentiles([o.model_seconds for o in mine]),
                },
            }
            if label != ref:
                diffs = [p[label].accuracy - p[ref].accuracy for p in pairs.values()]
                ref_wire = sum(p[ref].wire_bytes for p in pairs.values())
                row["vs"] = {
                    "reference": ref,
                    "pairs": len(diffs),
                    "mean_accuracy_difference": statistics.fmean(diffs),
                    "better": sum(d > 0 for d in diffs),
                    "same": sum(d == 0 for d in diffs),
                    "worse": sum(d < 0 for d in diffs),
                    "wire_bytes_ratio": (
                        sum(p[label].wire_bytes for p in pairs.values()) / ref_wire
                        if ref_wire
                        else None
                    ),
                }
            rows.append(row)
        return rows


def _scope(label: str) -> str:
    """An arm label as a memory-scope component (letters, digits, ``._-`` only)."""
    return "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in label)


OnEpisode = Callable[[ArmEntry, SplitTask, EpisodeResult], Awaitable[None] | None]


def tasks_for(config: ExperimentConfig, split: Literal["train", "validation"]) -> list[SplitTask]:
    splits = build_splits(plan_for(config.task))
    return splits.train if split == "train" else splits.validation


async def run_matched(
    entries: list[ArmEntry],
    *,
    store: ArtifactStore,
    memory: FileMemoryStore,
    split: Literal["train", "validation"] = "validation",
    limit: int | None = None,
    on_episode: OnEpisode | None = None,
    experiment_id: str = "matched",
    runner: CodecRunner | None = None,
    seeds: Sequence[int] | None = None,
    checkpoint: Callable[[], Awaitable[None]] | None = None,
    tasks: list[SplitTask] | None = None,
    probe: Probe | None = None,
    mismatch: Protocol | None = None,
) -> MatchedResult:
    """``runner`` runs arm E and F codecs in the sandbox (default: the shared pool).
    Each E or F arm gets one protocol session per seed, kept across that seed's
    tasks, so a stateful codec's dictionary is paid once per pair and seed.
    ``seeds`` restricts the run to some of the config's seeds (a launched run is one
    arm and one seed); ``checkpoint`` is awaited before every task (pause, cancel).
    ``tasks`` replaces the split's tasks: only the final test, opened by the evaluator
    for a frozen run (``ace.evaluator.final_test``), is passed this way. ``probe``
    and ``mismatch`` reach every episode (``ace.probes``)."""
    check_matched(entries)
    if tasks is None and split not in ("train", "validation"):
        raise MismatchError("the final test split is opened only by the evaluator")
    base = entries[0].config
    tasks = (tasks if tasks is not None else tasks_for(base, split))[:limit]
    result = MatchedResult([e.label for e in entries], split)
    meter = RunMeter(base)
    meter.start()
    worst: Spent | None = None  # the costliest episode so far, to predict the next task
    sessions: dict[str, ProtocolSession] = {}
    for seed in base.seeds if seeds is None else seeds:
        if seed not in base.seeds:
            raise MismatchError(f"seed {seed} is not one of the config's seeds")
        if any(e.protocol for e in entries):
            runner = runner or CodecRunner()
            sessions = {e.label: ProtocolSession(e.protocol, runner) for e in entries if e.protocol}
        for t in tasks:
            if checkpoint is not None:
                await checkpoint()
            if not meter.can_afford(len(entries), worst):
                break
            for i, e in enumerate(entries):
                before = (meter.spent.tokens, meter.elapsed(), meter.spent.cost)
                r = await run_episode(
                    e.config,
                    arm=e.arm,
                    seed=seed,
                    store=store,
                    memory=memory,
                    # memory (arm D notes) belongs to one pair in one seed
                    experiment_id=f"{experiment_id}-{_scope(e.label)}-s{seed}",
                    task=t.task,
                    budget_cap=meter.episode_cap(len(entries) - i),
                    session=sessions.get(e.label),
                    probe=probe,
                    mismatch=mismatch,
                )
                meter.charge(r)
                one = Spent(
                    meter.spent.tokens - before[0],
                    meter.elapsed() - before[1],
                    None
                    if meter.spent.cost is None or before[2] is None
                    else meter.spent.cost - before[2],
                )
                if worst is None or one.tokens > worst.tokens or one.seconds > worst.seconds:
                    worst = one
                result.outcomes.append(outcome_of(e.label, r))
                if on_episode is not None:
                    maybe = on_episode(e, t, r)
                    if maybe is not None:
                        await maybe
        if meter.stop_reason:
            break
    result.budget = meter.report()
    return result
