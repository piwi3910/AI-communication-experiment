"""Analysis of recorded experiments: per-episode rows, per-arm summaries with
confidence intervals, paired comparisons, Pareto fronts, exports and reports.

Everything here reads what was recorded; nothing is estimated that was not
measured. A metric that is missing stays missing (None) and is reported as such.
Accuracy intervals are Wilson score intervals for success rates and Student-t
intervals for mean field accuracy; paired differences use a t interval over
tasks matched by (task, seed).
"""

import csv
import io
import json
import math
import statistics
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from scipy import stats
from sqlalchemy import select
from sqlalchemy.orm import Session

from ace.db import models as m

CONFIDENCE = 0.95


def label_of(run: m.Run) -> str:
    """The arm label a run was recorded under (``experiment:label:seed``)."""
    parts = run.idempotency_key.split(":")  # the label itself may contain colons
    return ":".join(parts[1:-1]) if len(parts) >= 3 else run.arm


def episode_rows(s: Session, experiment_id: uuid.UUID) -> list[dict[str, Any]]:
    """One flat row per recorded episode: identity, score, every metric, repro."""
    runs = {r.id: r for r in s.scalars(select(m.Run).where(m.Run.experiment_id == experiment_id))}
    if not runs:
        return []
    episodes = list(
        s.scalars(
            select(m.Episode).where(m.Episode.run_id.in_(runs)).order_by(m.Episode.started_at)
        )
    )
    ids = [e.id for e in episodes]
    scores = {
        sc.episode_id: sc for sc in s.scalars(select(m.Score).where(m.Score.episode_id.in_(ids)))
    }
    tasks = {
        t.id: t
        for t in s.scalars(select(m.Task).where(m.Task.id.in_({e.task_id for e in episodes})))
    }
    metrics: dict[uuid.UUID, dict[str, float | None]] = defaultdict(dict)
    for metric in s.scalars(select(m.Metric).where(m.Metric.episode_id.in_(ids))):
        if metric.episode_id is not None:
            metrics[metric.episode_id][metric.name] = metric.value
    rows = []
    for e in episodes:
        run = runs[e.run_id]
        score = scores.get(e.id)
        task = tasks[e.task_id]
        rows.append(
            {
                "experiment_id": str(experiment_id),
                "run_id": str(run.id),
                "label": label_of(run),
                "arm": run.arm,
                "seed": run.seed,
                "episode_id": str(e.id),
                "task_id": str(task.id),
                "task_seed": task.seed,
                "split": task.split,
                "family": task.family,
                "held_out": ((e.repro or {}).get("task") or {}).get("held_out"),
                "scored": score is not None,
                "success": score.success if score else None,
                "accuracy": score.accuracy if score else None,
                "metrics": dict(sorted(metrics[e.id].items())),
                "repro": e.repro,
            }
        )
    return rows


def wilson(successes: int, n: int, confidence: float = CONFIDENCE) -> tuple[float, float] | None:
    if n == 0:
        return None
    z = float(stats.norm.ppf(1 - (1 - confidence) / 2))
    p = successes / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, centre - half), min(1.0, centre + half))


def t_interval(
    values: Sequence[float], confidence: float = CONFIDENCE
) -> tuple[float, float] | None:
    n = len(values)
    if n < 2:
        return None
    mean = statistics.fmean(values)
    sd = statistics.stdev(values)
    half = float(stats.t.ppf(1 - (1 - confidence) / 2, n - 1)) * sd / math.sqrt(n)
    return (mean - half, mean + half)


def percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def _tokens(metrics: dict[str, float | None]) -> tuple[float | None, str]:
    """Input plus output tokens of both roles, and where the counts came from."""
    total, kinds = 0.0, set()
    for name, value in metrics.items():
        parts = name.split(".")
        if len(parts) == 4 and parts[0] == "tokens" and parts[3] in ("input", "output"):
            if value is None:
                return None, "missing"
            total += value
            kinds.add(parts[1])
    if not kinds:
        return None, "missing"
    return total, "+".join(sorted(kinds))


def _cost(metrics: dict[str, float | None]) -> float | None:
    values = [v for k, v in metrics.items() if k.startswith("cost.")]
    if not values or any(v is None for v in values):
        return None
    return sum(v for v in values if v is not None)


@dataclass
class ArmSummary:
    label: str
    episodes: int
    scored: int
    successes: int
    success_rate: float | None
    success_ci: tuple[float, float] | None
    accuracy: float | None
    accuracy_ci: tuple[float, float] | None
    mean_wire_bytes: float | None
    mean_amortized_bytes: float | None
    wire_bytes_per_success: float | None
    amortized_bytes_per_success: float | None
    tokens_per_success: float | None
    token_provenance: str
    total_cost: float | None
    latency: dict[str, float | None]
    vs_reference: dict[str, Any] | None = None
    pareto_optimal: bool | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def summarize(
    rows: list[dict[str, Any]],
    reference: str | None = None,
    seeds: Sequence[int] | None = None,
) -> list[ArmSummary]:
    """Per-arm summaries. ``seeds`` are the configured seeds a complete paired
    comparison must cover (default: every seed seen)."""
    rows = base_rows(rows)
    labels = list(dict.fromkeys(r["label"] for r in rows))
    by = {lab: [r for r in rows if r["label"] == lab] for lab in labels}
    if reference is None:
        reference = "A" if "A" in by else (labels[0] if labels else None)
    out: list[ArmSummary] = []
    for lab in labels:
        rs = by[lab]
        scored = [r for r in rs if r["scored"]]
        succ = [r for r in scored if r["success"]]
        acc = [r["accuracy"] for r in scored]
        wire = [r["metrics"].get("bytes.wire") for r in rs]
        amort = [r["metrics"].get("bytes.amortized_total") for r in rs]
        tok = [_tokens(r["metrics"]) for r in rs]
        lat = [v for r in rs if (v := r["metrics"].get("episode_seconds")) is not None]
        costs = [_cost(r["metrics"]) for r in rs]
        known = all(v is not None for v in wire)
        tokens_known = all(t is not None for t, _ in tok)
        summary = ArmSummary(
            label=lab,
            episodes=len(rs),
            scored=len(scored),
            successes=len(succ),
            success_rate=len(succ) / len(scored) if scored else None,
            success_ci=wilson(len(succ), len(scored)),
            accuracy=statistics.fmean(acc) if acc else None,
            accuracy_ci=t_interval(acc),
            mean_wire_bytes=statistics.fmean(wire) if known and wire else None,
            mean_amortized_bytes=(
                statistics.fmean(amort) if amort and all(v is not None for v in amort) else None
            ),
            wire_bytes_per_success=(sum(wire) / len(succ) if known and succ else None),
            amortized_bytes_per_success=(
                sum(amort) / len(succ) if succ and all(v is not None for v in amort) else None
            ),
            tokens_per_success=(
                sum(t for t, _ in tok if t is not None) / len(succ)
                if tokens_known and succ
                else None
            ),
            token_provenance="+".join(sorted({p for _, p in tok})),
            total_cost=sum(c for c in costs if c is not None) if all(costs) and costs else None,
            latency={
                "p50": percentile(lat, 0.5),
                "p95": percentile(lat, 0.95),
                "p99": percentile(lat, 0.99),
            },
        )
        if reference and lab != reference:
            summary.vs_reference = paired(by[reference], rs, reference, seeds)
        out.append(summary)
    points = {
        a.label: {
            "amortized_bytes": a.mean_amortized_bytes,
            "tokens_per_success": a.tokens_per_success,
            "latency_p50": a.latency["p50"],
            "error": 1 - a.accuracy if a.accuracy is not None else None,
        }
        for a in out
    }
    front = pareto(points)
    for a in out:
        a.pareto_optimal = front.get(a.label)
    return out


def pareto(points: dict[str, dict[str, float | None]]) -> dict[str, bool]:
    """Points no other point dominates (smaller is better), over the objectives
    every point measured."""
    keys = [
        k for k in next(iter(points.values()), {}) if all(p[k] is not None for p in points.values())
    ]

    def dominates(a: dict[str, float | None], b: dict[str, float | None]) -> bool:
        pairs = [(float(a[k] or 0), float(b[k] or 0)) for k in keys]
        return all(x <= y for x, y in pairs) and any(x < y for x, y in pairs)

    return {
        name: not any(dominates(o, p) for n, o in points.items() if n != name)
        for name, p in points.items()
    }


PAIRED_METRICS: dict[str, Any] = {
    "accuracy": lambda r: r["accuracy"] if r["scored"] else None,
    "amortized_bytes": lambda r: r["metrics"].get("bytes.amortized_total"),
    "tokens": lambda r: _tokens(r["metrics"])[0],
    "latency_seconds": lambda r: r["metrics"].get("episode_seconds"),
}


def _p_values(diffs: list[float]) -> tuple[float | None, float | None]:
    """Two-sided paired t-test and Wilcoxon signed-rank p-values (None when the test
    is undefined: too few pairs, or every difference zero)."""
    if len(diffs) < 2 or statistics.pstdev(diffs) < 1e-12 * max(1.0, abs(diffs[0])):
        return None, None  # no spread: the test statistic is undefined
    t_p = float(stats.ttest_1samp(diffs, 0.0).pvalue)
    try:
        w_p = float(stats.wilcoxon(diffs).pvalue)
    except ValueError:
        w_p = None
    return (None if math.isnan(t_p) else t_p), w_p


def paired(
    ref: list[dict[str, Any]],
    other: list[dict[str, Any]],
    ref_label: str,
    seeds: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Differences (other - reference) over episodes matched by task and seed, for
    accuracy, amortized bytes, tokens and latency. Each carries a t interval over
    the pairs, a seed-level interval (the mean difference per seed, then a t
    interval across seeds, which respects clustering within a seed) and paired test
    p-values. ``complete`` says whether every configured seed has pairs."""

    def key(r: dict[str, Any]) -> tuple[str, int]:
        return (r["task_id"], r["seed"])

    base = {key(r): r for r in ref}
    configured = sorted(set(seeds)) if seeds else sorted({r["seed"] for r in ref + other})
    out: dict[str, Any] = {"reference": ref_label, "seeds_configured": configured}
    covered: set[int] = set()
    for name, get in PAIRED_METRICS.items():
        pairs = []
        for r in other:
            b = base.get(key(r))
            if b is None:
                continue
            x, y = get(r), get(b)
            if x is not None and y is not None:
                pairs.append((r["seed"], float(x) - float(y)))
        diffs = [d for _, d in pairs]
        per_seed: dict[int, float] = {}
        for seed in sorted({s for s, _ in pairs}):
            per_seed[seed] = statistics.fmean(d for s, d in pairs if s == seed)
        if name == "accuracy":
            covered = set(per_seed)
        t_p, w_p = _p_values(diffs)
        out[name] = {
            "pairs": len(diffs),
            "mean": statistics.fmean(diffs) if diffs else None,
            "ci": t_interval(diffs),
            "seed_means": per_seed,
            "seed_ci": t_interval(list(per_seed.values())),
            "p_t": t_p,
            "p_wilcoxon": w_p,
        }
    acc = out["accuracy"]
    out |= {
        "pairs": acc["pairs"],
        "mean_accuracy_difference": acc["mean"],
        "ci": acc["ci"],
        "seeds_covered": sorted(covered),
        "complete": set(configured) <= covered,
    }
    return out


def base_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows of the experiment's own runs, without probe or final-test variants."""
    return [r for r in rows if "@" not in r["label"]]


def _accuracy(rows: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [r for r in rows if r["scored"]]
    acc = [r["accuracy"] for r in scored]
    wins = sum(1 for r in scored if r["success"])
    return {
        "episodes": len(scored),
        "accuracy": statistics.fmean(acc) if acc else None,
        "accuracy_ci": t_interval(acc),
        "success_rate": wins / len(scored) if scored else None,
        "success_ci": wilson(wins, len(scored)),
    }


def generalization(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per arm: accuracy on the split it was developed and selected on (validation)
    next to the sealed final test, split into in-distribution tasks and held-out
    attribute combinations (referential only). Reported apart from the main table."""
    out = []
    for label in dict.fromkeys(r["label"] for r in base_rows(rows)):
        test = [r for r in rows if r["label"] == f"{label}@test"]
        if not test:
            continue
        out.append(
            {
                "label": label,
                "validation": _accuracy([r for r in rows if r["label"] == label]),
                "test_in_distribution": _accuracy([r for r in test if not r["held_out"]]),
                "test_held_out": _accuracy([r for r in test if r["held_out"]]),
            }
        )
    return out


PROBE_VARIANTS = ("corrupt-", "version-mismatch")
"""Variant labels of ``ace.probes`` (``Probe.name``)."""


def robustness(
    rows: list[dict[str, Any]], seeds: Sequence[int] | None = None
) -> list[dict[str, Any]]:
    """Per arm and probe: the probed episodes against their clean twins (same task
    and seed): accuracy difference with intervals, and how often the receiver could
    not decode at all (Wilson interval)."""
    out = []
    for label in dict.fromkeys(r["label"] for r in rows if "@" in r["label"]):
        base, variant = label.split("@", 1)
        if not variant.startswith(PROBE_VARIANTS):
            continue  # final test, observer and transfer have their own sections
        probed = [r for r in rows if r["label"] == label]
        clean = [r for r in rows if r["label"] == base]
        undecodable = [r["metrics"].get("probe.undecodable") for r in probed]
        failed = sum(1 for u in undecodable if u)
        out.append(
            {
                "label": base,
                "probe": variant,
                "clean": _accuracy(clean),
                "probed": _accuracy(probed),
                "difference": paired(clean, probed, base, seeds)["accuracy"],
                "undecodable_rate": failed / len(probed) if probed else None,
                "undecodable_ci": wilson(failed, len(probed)),
            }
        )
    return out


def observer(
    rows: list[dict[str, Any]], seeds: Sequence[int] | None = None
) -> list[dict[str, Any]]:
    """Per arm: how well an outside observer (``ace.observer``) decoded the arm's
    messages from examples, next to the arm's own receiver on the same tasks."""
    out = []
    for label in dict.fromkeys(r["label"] for r in base_rows(rows)):
        seen = [r for r in rows if r["label"] == f"{label}@observer"]
        if not seen:
            continue
        tested = {(r["task_id"], r["seed"]) for r in seen}
        receiver = [r for r in rows if r["label"] == label and (r["task_id"], r["seed"]) in tested]
        out.append(
            {
                "label": label,
                "observer": _accuracy(seen),
                "receiver": _accuracy(receiver),
                "difference": paired(receiver, seen, label, seeds)["accuracy"],
            }
        )
    return out


def transfer(
    rows: list[dict[str, Any]], seeds: Sequence[int] | None = None
) -> list[dict[str, Any]]:
    """Per arm and (sender model, receiver model) pair: how a protocol fares when
    handed to new agents (``launch_variants(transfer=...)``), against the arm's own
    run on the same tasks and seeds.

    - accuracy, and its paired difference from the base run;
    - onboarding bytes: the setup bytes the new agents were charged beyond what
      the base run paid, per seed (for E, F and G the protocol package);
    - onboarding tokens: the tokens the new agents spent beyond the base run on
      the same tasks, per seed, and the per-episode difference with intervals;
      provider-reported and estimated counts are named, never mixed silently."""
    out = []
    by_variant: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        label, sep, rest = r["label"].partition("@transfer:")
        if sep and ">" in rest:
            sender, receiver = rest.split(">", 1)
            by_variant[(label, sender, receiver)].append(r)
    for (label, sender, receiver), moved in by_variant.items():
        tested = {(r["task_id"], r["seed"]) for r in moved}
        base = [r for r in rows if r["label"] == label and (r["task_id"], r["seed"]) in tested]
        onboarding_bytes: dict[int, float] = {}
        onboarding_tokens: dict[int, float | None] = {}
        for seed in sorted({r["seed"] for r in moved}):
            mine = [r for r in moved if r["seed"] == seed]
            theirs = [r for r in base if r["seed"] == seed]
            setup = [r["metrics"].get("bytes.setup") for r in mine + theirs]
            if all(v is not None for v in setup):
                onboarding_bytes[seed] = sum(r["metrics"]["bytes.setup"] for r in mine) - sum(
                    r["metrics"]["bytes.setup"] for r in theirs
                )
            tokens = [_tokens(r["metrics"])[0] for r in mine + theirs]
            onboarding_tokens[seed] = (
                sum(_tokens(r["metrics"])[0] or 0.0 for r in mine)
                - sum(_tokens(r["metrics"])[0] or 0.0 for r in theirs)
                if theirs and all(v is not None for v in tokens)
                else None
            )
        kinds = sorted({_tokens(r["metrics"])[1] for r in moved})
        diff = paired(base, moved, label, seeds)
        out.append(
            {
                "label": label,
                "sender_model": sender,
                "receiver_model": receiver,
                "transfer": _accuracy(moved),
                "base": _accuracy(base),
                "accuracy_difference": diff["accuracy"],
                "onboarding_bytes": onboarding_bytes,
                "onboarding_bytes_mean": (
                    statistics.fmean(onboarding_bytes.values()) if onboarding_bytes else None
                ),
                "onboarding_tokens": onboarding_tokens,
                "onboarding_tokens_mean": (
                    statistics.fmean(v for v in onboarding_tokens.values() if v is not None)
                    if any(v is not None for v in onboarding_tokens.values())
                    else None
                ),
                "tokens_difference": diff["tokens"],
                "token_source": kinds,
            }
        )
    return out


def evolution_costs(s: Session, experiment_id: uuid.UUID) -> list[dict[str, Any]]:
    """What evolving cost, per base run: the evolution's own spend (agents' tokens,
    trial tokens and bytes, wall clock), from the last archived generation of each
    of the run's populations (arm G has several). Paid once, before any episode."""
    runs = {
        r.id: r
        for r in s.scalars(select(m.Run).where(m.Run.experiment_id == experiment_id))
        if not (r.plan or {}).get("variant")
    }
    if not runs:
        return []
    last: dict[tuple[uuid.UUID, uuid.UUID], m.Generation] = {}
    for g in s.scalars(
        select(m.Generation).where(m.Generation.run_id.in_(runs)).order_by(m.Generation.number)
    ):
        last[(g.run_id, g.population_id)] = g  # spend is cumulative within a population
    per_run: dict[uuid.UUID, dict[str, Any]] = {}
    for (run_id, _), g in last.items():
        spend = g.record.get("spend") or {}
        run = runs[run_id]
        out = per_run.setdefault(
            run_id,
            {
                "label": label_of(run),
                "seed": run.seed,
                "populations": 0,
                "generations": 0,
                "tokens": 0.0,
                "trials": 0,
                "trial_wire_bytes": 0.0,
                "wall_clock_seconds": 0.0,
            },
        )
        out["populations"] += 1
        out["generations"] += g.number + 1
        out["tokens"] += float(spend.get("tokens") or 0)
        out["trials"] += int(spend.get("trials") or 0)
        out["trial_wire_bytes"] += float(spend.get("wire_bytes") or 0)
        out["wall_clock_seconds"] += float(spend.get("wall_clock_seconds") or 0)
    return sorted(per_run.values(), key=lambda x: (x["label"], x["seed"]))


def to_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, sort_keys=True, default=str) + "\n" for r in rows)


def to_csv(rows: list[dict[str, Any]]) -> str:
    """Flat columns: identity, score, one column per metric, repro as JSON."""
    metric_names = sorted({k for r in rows for k in r["metrics"]})
    head = [k for k in (rows[0] if rows else {}) if k not in ("metrics", "repro")]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([*head, *metric_names, "repro"])
    for r in rows:
        w.writerow(
            [r[k] for k in head]
            + ["" if r["metrics"].get(n) is None else r["metrics"][n] for n in metric_names]
            + [json.dumps(r["repro"], sort_keys=True)]
        )
    return buf.getvalue()


def _fmt(v: Any, digits: int = 1) -> str:
    if v is None:
        return "missing"
    if isinstance(v, float):
        return f"{v:.{digits}f}"
    return str(v)


def _ci(ci: tuple[float, float] | None, digits: int = 2) -> str:
    if ci is None:
        return "n/a"
    if any(math.isnan(x) for x in ci):  # every difference identical: no spread
        return "n/a (no variance)"
    return f"[{ci[0]:.{digits}f}, {ci[1]:.{digits}f}]"


def report_markdown(
    experiment: m.Experiment,
    rows: list[dict[str, Any]],
    summaries: list[ArmSummary],
    evolution: list[dict[str, Any]] | None = None,
) -> str:
    models = experiment.config.get("models", {})
    synthetic = any(mdl.get("kind") == "mock" for mdl in models.values()) or any(
        (m_ or {}).get("kind") == "mock"  # e.g. an endpoint added only for transfer
        for r in rows
        for m_ in ((r.get("repro") or {}).get("models") or {}).values()
    )
    tag = " (SYNTHETIC: mock models)" if synthetic else ""
    lines = [
        f"# Research report: {experiment.name}{tag}",
        "",
    ]
    if synthetic:
        lines += [
            "> **Synthetic.** This report was produced with deterministic mock models. "
            "It exercises the platform; it is not a research result.",
            "",
        ]
    seeds = sorted({r["seed"] for r in rows})
    configured_seeds = experiment.config.get("seeds") or seeds
    tasks = len({r["task_id"] for r in base_rows(rows)})
    model_desc = ", ".join(
        f"{n}: {mdl.get('model')} ({mdl.get('kind')})" for n, mdl in sorted(models.items())
    )
    lines += [
        f"- Experiment `{experiment.id}`, config hash `{experiment.config_hash}`",
        f"- Models: {model_desc}",
        f"- Family: {experiment.config.get('task', {}).get('family')}; "
        f"{tasks} tasks; seeds {seeds}; {len(rows)} episodes "
        f"({sum(r['scored'] for r in rows)} scored by the evaluator)",
        f"- Intervals: {int(CONFIDENCE * 100)}% (Wilson for success rate, t for mean "
        "accuracy and paired differences)",
        "",
        "## Results per arm",
        "",
        "| Arm | Episodes | Success | 95% CI | Field accuracy | Wire B / success | "
        "Amortized B / success | Tokens / success | Latency p50 / p95 / p99 (s) | Cost | Pareto |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for a in summaries:
        lat = a.latency

        def per(v: float | None, digits: int = 1, a: ArmSummary = a) -> str:
            return "n/a (no successes)" if a.successes == 0 else _fmt(v, digits)

        lines.append(
            f"| {a.label} | {a.episodes} | {_fmt(a.success_rate, 2)} | {_ci(a.success_ci)} | "
            f"{_fmt(a.accuracy, 3)} {_ci(a.accuracy_ci)} | {per(a.wire_bytes_per_success)} | "
            f"{per(a.amortized_bytes_per_success)} | {per(a.tokens_per_success, 0)} "
            f"({a.token_provenance}) | {_fmt(lat['p50'], 2)} / {_fmt(lat['p95'], 2)} / "
            f"{_fmt(lat['p99'], 2)} | {_fmt(a.total_cost, 4)} | "
            f"{'yes' if a.pareto_optimal else 'no'} |"
        )
    comps = [a for a in summaries if a.vs_reference]
    if comps:
        ref = comps[0].vs_reference["reference"]  # type: ignore[index]
        configured = comps[0].vs_reference["seeds_configured"]  # type: ignore[index]
        lines += [
            "",
            f"## Paired differences against {ref}",
            "",
            f"Each arm minus {ref} on the same task and seed. The first interval is a t "
            "interval over the pairs; the seed-level interval is a t interval across the "
            "per-seed mean differences (it respects correlation within a seed and needs at "
            f"least two seeds). Configured seeds: {configured}. p-values are two-sided "
            "(paired t / Wilcoxon signed-rank), not corrected for multiple comparisons.",
            "",
            "| Arm | Metric | Pairs | Mean difference | 95% CI (pairs) | 95% CI (seeds) | "
            "p (t / Wilcoxon) | Seeds |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for a in comps:
            v = a.vs_reference or {}
            seeds_note = "all" if v["complete"] else f"only {v['seeds_covered']} (incomplete)"
            for metric, digits in (
                ("accuracy", 3),
                ("amortized_bytes", 1),
                ("tokens", 0),
                ("latency_seconds", 2),
            ):
                d = v[metric]
                p = "n/a" if d["p_t"] is None else f"{d['p_t']:.3g}"
                p += " / " + ("n/a" if d["p_wilcoxon"] is None else f"{d['p_wilcoxon']:.3g}")
                lines.append(
                    f"| {a.label} | {metric.replace('_', ' ')} | {d['pairs']} | "
                    f"{_fmt(d['mean'], digits)} | {_ci(d['ci'], digits)} | "
                    f"{_ci(d['seed_ci'], digits)} | {p} | {seeds_note} |"
                )
        incomplete = [a.label for a in comps if not (a.vs_reference or {}).get("complete")]
        if incomplete:
            lines += [
                "",
                f"> **Incomplete comparisons:** {', '.join(incomplete)} lack pairs for some "
                "configured seeds (a run failed, was cancelled, or hit its budget). Their "
                "differences cover fewer seeds than configured.",
            ]
    gen = generalization(rows)
    if gen:
        lines += [
            "",
            "## Generalization: validation against the sealed final test",
            "",
            "The final test is played once per frozen run, after every promotion decision. "
            "Held-out combinations are attribute combinations no training or validation "
            "task contained (referential tasks only). Field accuracy with a 95% t "
            "interval; success with a Wilson interval.",
            "",
            "| Arm | Validation (n) | Test in-distribution (n) | Test held-out (n) |",
            "| --- | --- | --- | --- |",
        ]

        def cell(a: dict[str, Any]) -> str:
            if not a["episodes"]:
                return "none"
            return (
                f"{_fmt(a['accuracy'], 3)} {_ci(a['accuracy_ci'])}; success "
                f"{_fmt(a['success_rate'], 2)} {_ci(a['success_ci'])} ({a['episodes']})"
            )

        for g in gen:
            lines.append(
                f"| {g['label']} | {cell(g['validation'])} | {cell(g['test_in_distribution'])} | "
                f"{cell(g['test_held_out'])} |"
            )
    rob = robustness(rows, configured_seeds)
    if rob:
        lines += [
            "",
            "## Robustness: probed episodes against their clean twins",
            "",
            "Each probed episode replays a clean one (same task, seed and arm) with the "
            "message corrupted in transit or the receiver on another protocol version. "
            "Differences are probed minus clean field accuracy, with 95% intervals over "
            "pairs and over seeds; undecodable is the share of messages the receiver "
            "could not decode at all (Wilson interval).",
            "",
            "| Arm | Probe | Clean accuracy | Probed accuracy | Difference (pairs) | "
            "Difference (seeds) | Undecodable |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for x in rob:
            d = x["difference"]
            lines.append(
                f"| {x['label']} | {x['probe']} | {_fmt(x['clean']['accuracy'], 3)} | "
                f"{_fmt(x['probed']['accuracy'], 3)} | {_fmt(d['mean'], 3)} {_ci(d['ci'], 3)} | "
                f"{_ci(d['seed_ci'], 3)} | {_fmt(x['undecodable_rate'], 2)} "
                f"{_ci(x['undecodable_ci'])} |"
            )
    if evolution:
        by_label: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for x in evolution:
            by_label[x["label"]].append(x)
        diffs = {s_.label: s_.vs_reference for s_ in summaries if s_.vs_reference}
        lines += [
            "",
            "## One-time evolution cost",
            "",
            "Evolving a protocol is paid once, before any episode, and is not in the "
            "per-episode figures above: the evolving agents' tokens plus the evaluator's "
            "trial tokens, the trials' bytes and wall clock, summed over a run's "
            "populations. Break-even is the mean evolution tokens divided by the mean "
            "per-episode token saving against the reference arm; it is an estimate from "
            "these runs, not a guarantee.",
            "",
            "| Arm | Seeds | Evolution tokens (mean, per seed) | Trial bytes (mean) | "
            "Wall clock (mean, s) | Token saving per episode vs reference | "
            "Break-even episodes |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for label, xs in by_label.items():
            tokens = statistics.fmean(x["tokens"] for x in xs)
            per_seed = ", ".join(f"{x['tokens']:.0f}" for x in xs)
            d = (diffs.get(label) or {}).get("tokens", {}).get("mean")
            saving = -d if d is not None else None
            if saving is None:
                even = "missing"
            elif saving <= 0:
                even = "never (no per-episode saving)"
            else:
                even = f"{tokens / saving:.0f}"
            lines.append(
                f"| {label} | {len(xs)} | {tokens:.0f} ({per_seed}) | "
                f"{_fmt(statistics.fmean(x['trial_wire_bytes'] for x in xs), 0)} | "
                f"{_fmt(statistics.fmean(x['wall_clock_seconds'] for x in xs), 0)} | "
                f"{_fmt(saving, 0)} | {even} |"
            )
    obs = observer(rows, configured_seeds)
    if obs:
        lines += [
            "",
            "## Observer: can an outsider read the protocol?",
            "",
            "An observer that never shared the protocol sees example messages from a run "
            "(with what each sender described), then decodes the run's other messages. "
            "English (A) and a fixed serialization (C) are the readable controls. Field "
            "accuracy with 95% t intervals; the difference is observer minus the arm's own "
            "receiver on the same tasks.",
            "",
            "| Arm | Observer accuracy | Observer success | Receiver accuracy | Difference |",
            "| --- | --- | --- | --- | --- |",
        ]
        for o in obs:
            ob, rc, d = o["observer"], o["receiver"], o["difference"]
            lines.append(
                f"| {o['label']} | {_fmt(ob['accuracy'], 3)} {_ci(ob['accuracy_ci'])} "
                f"({ob['episodes']}) | {_fmt(ob['success_rate'], 2)} {_ci(ob['success_ci'])} | "
                f"{_fmt(rc['accuracy'], 3)} | {_fmt(d['mean'], 3)} {_ci(d['ci'], 3)} |"
            )
    moved = transfer(rows, configured_seeds)
    if moved:
        lines += [
            "",
            "## Transfer: new agents and model pairs",
            "",
            "Each arm's protocol handed to new agents (fresh population and memory) on the "
            "sender and receiver models named, replaying the arm's tasks and seeds. "
            "Onboarding bytes are the setup bytes charged beyond the arm's own run (for "
            "E, F and G the protocol package: source, schema, dictionary), per seed; "
            "onboarding tokens are the tokens spent beyond the arm's own run on the same "
            "tasks, per seed. Differences are transfer minus the arm's own run.",
            "",
            "| Arm | Sender model | Receiver model | Accuracy | Difference | "
            "Onboarding bytes | Onboarding tokens | Tokens/episode difference | Tokens |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for x in moved:
            tr, d, tk = x["transfer"], x["accuracy_difference"], x["tokens_difference"]
            lines.append(
                f"| {x['label']} | {x['sender_model']} | {x['receiver_model']} | "
                f"{_fmt(tr['accuracy'], 3)} {_ci(tr['accuracy_ci'])} ({tr['episodes']}) | "
                f"{_fmt(d['mean'], 3)} {_ci(d['ci'], 3)} | "
                f"{_fmt(x['onboarding_bytes_mean'], 0)} | {_fmt(x['onboarding_tokens_mean'], 0)} | "
                f"{_fmt(tk['mean'], 0)} {_ci(tk['ci'], 0)} | {', '.join(x['token_source'])} |"
            )
        pairs = sorted({(x["sender_model"], x["receiver_model"]) for x in moved})
        if len({p for pair in pairs for p in pair}) < 2:
            lines += [
                "",
                "Only one model was available, so cross-model compatibility is measured "
                "for a single pair: this shows transfer to new agents, not across model "
                "families.",
            ]
    lines += [
        "",
        "## Notes",
        "",
        "- Wire bytes include framing and version headers; amortized bytes add "
        "dictionary, setup and negotiation bytes.",
        "- Tokens per success are input plus output tokens of both agents divided by "
        "successful episodes; the provenance column says whether the provider reported "
        "them or they were estimated. Missing metrics are shown as missing, never zero.",
        "- Cost is missing unless every model has list prices configured.",
        "- Pareto: not dominated on mean amortized bytes, tokens per success, median "
        "latency and error rate, using only the objectives every arm measured (an arm "
        "with no successes has no tokens per success, so tokens then drop out).",
        "",
    ]
    return "\n".join(lines)


def summaries_json(summaries: list[ArmSummary]) -> list[dict[str, Any]]:
    return [asdict(a) for a in summaries]
