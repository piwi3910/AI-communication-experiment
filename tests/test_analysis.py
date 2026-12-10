import csv
import io
import json
import uuid
from typing import Any

from ace import analysis
from ace.db import models as m


def _row(
    label: str, task: str, acc: float, wire: float, tokens: float, secs: float
) -> dict[str, Any]:
    return {
        "experiment_id": "e",
        "run_id": f"r-{label}",
        "label": label,
        "arm": label[0],
        "seed": 1,
        "episode_id": f"{label}-{task}",
        "task_id": task,
        "task_seed": 0,
        "split": "validation",
        "family": "record",
        "scored": True,
        "success": acc == 1.0,
        "accuracy": acc,
        "metrics": {
            "bytes.wire": wire,
            "bytes.amortized_total": wire + 10,
            "tokens.provider.sender.input": tokens / 2,
            "tokens.provider.receiver.output": tokens / 2,
            "tokens.provider.sender.reasoning": 999.0,  # inside output, not added again
            "episode_seconds": secs,
        },
        "repro": {"git": "abc"},
    }


ROWS = [
    *[_row("A", f"t{i}", 1.0, 100, 1000, 10 + i) for i in range(4)],
    *[_row("B", f"t{i}", 1.0 if i < 3 else 0.5, 40, 800, 5) for i in range(4)],
]


def test_summary_per_arm_with_paired_difference_and_intervals() -> None:
    a, b = analysis.summarize(ROWS)
    assert (a.label, a.success_rate, a.wire_bytes_per_success) == ("A", 1.0, 100.0)
    assert a.tokens_per_success == 1000.0 and a.token_provenance == "provider"
    assert a.latency["p50"] == 11.5
    assert b.success_rate == 0.75 and b.wire_bytes_per_success == 160 / 3
    assert b.amortized_bytes_per_success == 200 / 3
    assert b.vs_reference is not None
    assert b.vs_reference["pairs"] == 4
    assert b.vs_reference["mean_accuracy_difference"] == -0.125
    lo, hi = b.vs_reference["ci"]
    assert lo < -0.125 < hi
    assert b.success_ci is not None and b.success_ci[0] < 0.75 < b.success_ci[1]
    assert a.pareto_optimal and b.pareto_optimal  # neither dominates the other


def test_a_missing_metric_stays_missing() -> None:
    rows = [dict(r, metrics={**r["metrics"], "tokens.provider.sender.input": None}) for r in ROWS]
    a, _ = analysis.summarize(rows)
    assert a.tokens_per_success is None
    assert "missing" in analysis.report_markdown(_exp("real"), rows, [a])


def test_wilson_and_t_intervals() -> None:
    assert analysis.wilson(0, 0) is None
    lo, hi = analysis.wilson(10, 10)  # type: ignore[misc]
    assert abs(hi - 1.0) < 1e-9 and 0.6 < lo < 0.75
    assert analysis.t_interval([1.0]) is None


def test_exports_carry_every_metric_and_the_repro_metadata() -> None:
    lines = analysis.to_jsonl(ROWS).splitlines()
    assert len(lines) == 8 and json.loads(lines[0])["repro"] == {"git": "abc"}
    table = list(csv.DictReader(io.StringIO(analysis.to_csv(ROWS))))
    assert len(table) == 8
    assert table[0]["bytes.wire"] == "100" and json.loads(table[0]["repro"]) == {"git": "abc"}


def _exp(kind: str) -> m.Experiment:
    return m.Experiment(
        id=uuid.uuid4(),
        name="demo",
        config_hash="h",
        config={"models": {"q": {"kind": kind, "model": "x"}}, "task": {"family": "record"}},
    )


def test_reports_from_mock_runs_are_labelled_synthetic_in_title_and_body() -> None:
    text = analysis.report_markdown(_exp("mock"), ROWS, analysis.summarize(ROWS))
    title, *body = text.splitlines()
    assert "SYNTHETIC" in title
    assert any("**Synthetic.**" in line for line in body)
    real = analysis.report_markdown(_exp("openai"), ROWS, analysis.summarize(ROWS))
    assert "ynthetic" not in real


def test_reports_show_bytes_and_tokens_per_success_amortized_cost_and_percentiles() -> None:
    text = analysis.report_markdown(_exp("openai"), ROWS, analysis.summarize(ROWS))
    for heading in (
        "Wire B / success",
        "Amortized B / success",
        "Tokens / success",
        "p50 / p95 / p99",
        "Cost",
    ):
        assert heading in text
    assert "| B | 4 | 0.75 |" in text


def test_labels_with_colons_survive() -> None:
    run = m.Run(idempotency_key="e:C:msgpack+zstd:3", arm="C")
    assert analysis.label_of(run) == "C:msgpack+zstd"
    assert analysis.label_of(m.Run(idempotency_key="other", arm="A")) == "A"


def test_per_success_figures_say_why_they_are_absent() -> None:
    rows = [dict(r, success=False, accuracy=0.2) for r in ROWS if r["label"] == "A"]
    text = analysis.report_markdown(_exp("openai"), rows, analysis.summarize(rows))
    assert "n/a (no successes)" in text


def _seeded(label: str, seed: int, task: str, acc: float, wire: float) -> dict[str, Any]:
    return dict(_row(label, task, acc, wire, 1000, 10.0), seed=seed, run_id=f"{label}{seed}")


MULTI = [
    _seeded(lab, seed, f"t{i}", acc, wire)
    for seed in (1, 2, 3)
    for i in range(5)
    for lab, acc, wire in (("A", 1.0, 100.0), ("B", 1.0 - 0.1 * ((i + seed) % 3), 40.0 + seed))
]


def test_multi_seed_comparisons_are_paired_with_seed_level_intervals() -> None:
    _, b = analysis.summarize(MULTI, seeds=[1, 2, 3])
    v = b.vs_reference
    assert v is not None and v["complete"] and v["seeds_covered"] == [1, 2, 3]
    acc = v["accuracy"]
    assert acc["pairs"] == 15 and set(acc["seed_means"]) == {1, 2, 3}
    assert acc["ci"] is not None and acc["seed_ci"] is not None
    assert acc["p_t"] is not None and acc["p_t"] < 0.05  # B loses accuracy
    by = v["amortized_bytes"]
    assert by["mean"] == -58.0 and by["seed_ci"] is not None  # (40+s+10) - 110, mean s = 2


def test_a_comparison_missing_a_configured_seed_is_flagged() -> None:
    rows = [r for r in MULTI if not (r["label"] == "B" and r["seed"] == 3)]
    _, b = analysis.summarize(rows, seeds=[1, 2, 3])
    assert b.vs_reference is not None
    assert not b.vs_reference["complete"] and b.vs_reference["seeds_covered"] == [1, 2]
    text = analysis.report_markdown(_exp("openai"), rows, analysis.summarize(rows, seeds=[1, 2, 3]))
    assert "Incomplete comparisons" in text and "only [1, 2] (incomplete)" in text


def test_every_reported_difference_carries_an_interval() -> None:
    text = analysis.report_markdown(
        _exp("openai"), MULTI, analysis.summarize(MULTI, seeds=[1, 2, 3])
    )
    section = text.split("## Paired differences against A")[1].split("## Notes")[0]
    rows = [line for line in section.splitlines() if line.startswith("| B |")]
    assert len(rows) == 4  # accuracy, bytes, tokens, latency
    for line in rows:
        cells = [c.strip() for c in line.strip("|").split("|")]
        assert cells[4].startswith("[") or cells[4].startswith("n/a"), line  # pair CI
        assert cells[5].startswith("[") or cells[5].startswith("n/a"), line  # seed CI


def _variant(row: dict[str, Any], label: str, **kw: Any) -> dict[str, Any]:
    return dict(row, label=label, run_id=f"{label}-run", **kw)


def test_generalization_is_reported_apart_from_the_main_table() -> None:
    a_rows = [r for r in ROWS if r["label"] == "A"]
    test = [
        _variant(
            r, "A@test", task_id=f"x{i}", held_out=i % 2 == 0, accuracy=0.5 if i % 2 == 0 else 1.0
        )
        for i, r in enumerate(a_rows)
    ]
    rows = ROWS + test
    assert [a.label for a in analysis.summarize(rows)] == ["A", "B"]  # variants stay out
    (g,) = analysis.generalization(rows)
    assert g["label"] == "A" and g["validation"]["accuracy"] == 1.0
    assert g["test_in_distribution"]["accuracy"] == 1.0 and g["test_held_out"]["accuracy"] == 0.5
    text = analysis.report_markdown(_exp("openai"), rows, analysis.summarize(rows))
    assert "## Generalization" in text and "| A |" in text.split("## Generalization")[1]


def test_robustness_pairs_probed_episodes_with_their_clean_twins() -> None:
    b_rows = [r for r in ROWS if r["label"] == "B"]
    probed = [
        _variant(
            r,
            "B@corrupt-0.1",
            accuracy=r["accuracy"] - 0.25,
            metrics={**r["metrics"], "probe.undecodable": float(i == 0)},
        )
        for i, r in enumerate(b_rows)
    ]
    rows = ROWS + probed
    (x,) = analysis.robustness(rows)
    assert (x["label"], x["probe"]) == ("B", "corrupt-0.1")
    assert x["difference"]["mean"] == -0.25 and x["difference"]["pairs"] == 4
    assert x["undecodable_rate"] == 0.25 and x["undecodable_ci"] is not None
    text = analysis.report_markdown(_exp("openai"), rows, analysis.summarize(rows))
    assert "## Robustness" in text and "| B | corrupt-0.1 |" in text


def test_the_report_counts_the_one_time_evolution_cost_and_its_break_even() -> None:
    def cost(label: str, seed: int, tokens: float) -> dict[str, Any]:
        return {
            "label": label,
            "seed": seed,
            "populations": 1,
            "generations": 4,
            "tokens": tokens,
            "trials": 84,
            "trial_wire_bytes": 6000.0,
            "wall_clock_seconds": 300.0,
        }

    evolution = [cost("B", 1, 9000), cost("B", 2, 11000), cost("A", 1, 500)]
    text = analysis.report_markdown(
        _exp("openai"), ROWS, analysis.summarize(ROWS), evolution=evolution
    )
    assert "## One-time evolution cost" in text
    # B saves 200 tokens per episode against A: 10000 / 200 = 50 episodes to break even
    assert "| B | 2 | 10000 (9000, 11000) | 6000 | 300 | 200 | 50 |" in text
    assert "| A | 1 | 500 (500) | 6000 | 300 | missing | missing |" in text  # the reference
    assert "One-time evolution cost" not in analysis.report_markdown(
        _exp("openai"), ROWS, analysis.summarize(ROWS)
    )


def test_robustness_holds_only_probes() -> None:
    rows = [
        *[_row("A", f"t{i}", 1.0, 100, 1000, 10) for i in range(3)],
        *[{**_row("A", f"t{i}", 0.5, 100, 1000, 10), "label": "A@corrupt-0.05"} for i in range(3)],
        *[{**_row("A", f"t{i}", 1.0, 100, 1000, 10), "label": "A@observer"} for i in range(3)],
        *[{**_row("A", f"t{i}", 1.0, 100, 1000, 10), "label": "A@transfer:q>q"} for i in range(3)],
        *[
            {**_row("A", f"t{i}", 1.0, 100, 1000, 10), "label": "A@version-mismatch"}
            for i in range(3)
        ],
    ]
    assert [r["probe"] for r in analysis.robustness(rows)] == ["corrupt-0.05", "version-mismatch"]
