"""Command-line entry point."""

import argparse
import asyncio
import json
import os
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ace import __version__
from ace.config import Arm, ConfigError, load_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ace", description="Emergent agent communication lab.")
    parser.add_argument("--version", action="version", version=f"ace {__version__}")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="run one episode from an experiment config")
    run.add_argument("config", type=Path, help="experiment config (YAML)")
    run.add_argument("--arm", default="A", choices=[a.value for a in Arm])
    run.add_argument("--seed", type=int, help="episode seed (default: the config's first)")
    run.add_argument(
        "--out", type=Path, default=Path(".ace"), help="local run directory (default: .ace)"
    )
    run.add_argument(
        "--no-db",
        action="store_true",
        help="do not record to PostgreSQL even when ACE_DATABASE_URL is set",
    )
    matched = sub.add_parser(
        "matched", help="run every configured arm on identical tasks and seeds, paired"
    )
    matched.add_argument("config", type=Path, help="experiment config (YAML)")
    matched.add_argument("--split", default="validation", choices=["train", "validation"])
    matched.add_argument("--limit", type=int, help="run only the first N tasks of the split")
    matched.add_argument("--out", type=Path, default=Path(".ace"))
    matched.add_argument("--no-db", action="store_true", help="do not record to PostgreSQL")
    matched.add_argument(
        "--protocol",
        action="append",
        default=[],
        metavar="ARM=FILE",
        help="codec source for arm E or F (repeatable), e.g. E=codec.py",
    )
    runtime = sub.add_parser("runtime", help="manage the pinned WASI runtime codecs run in")
    runtime.add_argument("action", choices=["fetch", "path"])

    evolve = sub.add_parser(
        "evolve", help="evolve arm E/F protocols with LLM agents, then compare every arm"
    )
    evolve.add_argument("config", type=Path, help="experiment config (YAML)")
    evolve.add_argument("--arms", nargs="+", default=["E", "F"], choices=["E", "F"])
    evolve.add_argument("--matched", action="store_true", help="then run every configured arm")
    evolve.add_argument("--limit", type=int, help="matched: only the first N validation tasks")
    evolve.add_argument("--out", type=Path, default=Path(".ace"))
    evolve.add_argument("--skip-check", action="store_true", help="do not check the models first")

    check = sub.add_parser("check", help="check that the gateway and every configured model answer")
    check.add_argument("config", type=Path, help="experiment config (YAML)")
    worker = sub.add_parser("worker", help="execute launched runs from the queue (ace.launch)")
    worker.add_argument("--once", action="store_true", help="execute at most one run, then exit")
    worker.add_argument("--idle-seconds", type=float, default=2.0)
    sub.add_parser("openapi", help="print the REST API's OpenAPI spec (JSON)")
    report = sub.add_parser("report", help="Markdown research report for a recorded experiment")
    report.add_argument("experiment_id", type=uuid.UUID)
    export = sub.add_parser("export", help="export a recorded experiment's episodes and metrics")
    export.add_argument("experiment_id", type=uuid.UUID)
    export.add_argument("--format", choices=("csv", "jsonl"), default="jsonl")
    for p in (run, matched):
        p.add_argument("--skip-check", action="store_true", help="do not check the models first")
    return parser


def _runtime(args: argparse.Namespace) -> int:
    from ace.sandbox.runtime import RuntimeMissing, fetch, runtime_path

    if args.action == "fetch":
        print(fetch())
        return 0
    try:
        print(runtime_path())
    except RuntimeMissing as e:
        print(e, file=sys.stderr)
        return 1
    return 0


def _matched(args: argparse.Namespace) -> int:
    from ace.agents import FileMemoryStore
    from ace.episode import EpisodeResult
    from ace.matched import ArmEntry, MismatchError, entries_for, run_matched
    from ace.store import FileStore, default_store
    from ace.tasks.splits import SplitTask

    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    if not _preflight(config, args):
        return 3
    store = (
        FileStore(args.out / "artifacts") if args.no_db else default_store(args.out / "artifacts")
    )
    done: list[tuple[ArmEntry, SplitTask, EpisodeResult]] = []
    matched_id = uuid.uuid4().hex[:12]
    try:
        result = asyncio.run(
            run_matched(
                entries_for(config, protocols=_protocols(args.protocol)),
                store=store,
                memory=FileMemoryStore(args.out / "memory"),
                split=args.split,
                limit=args.limit,
                on_episode=lambda e, t, r: done.append((e, t, r)),
                experiment_id=matched_id,
            )
        )
    except MismatchError as e:
        print(f"not a matched run: {e}", file=sys.stderr)
        return 2
    out = args.out / "matched" / matched_id
    out.mkdir(parents=True, exist_ok=True)
    with (out / "outcomes.jsonl").open("w") as f:
        for o in result.outcomes:
            f.write(json.dumps(o.__dict__) + "\n")
    report = {
        "config_hash": config.config_hash(),
        "split": result.split,
        "synthetic": any(m.kind == "mock" for m in config.models.values()),
        "arms": result.report(),
        "budget": result.budget,
    }
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    recorded: dict[str, str | None] = {"local": str(out), "database": None}
    if os.environ.get("ACE_DATABASE_URL") and not args.no_db:
        recorded |= _record_matched(config, store, done)
    print(json.dumps(report | {"recorded": recorded}, indent=2))
    return 0


def _record_matched(config: Any, store: Any, done: list[Any]) -> dict[str, str | None]:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from ace.db import database_url, evaluator_database_url
    from ace.evaluator.service import score_episode
    from ace.recording import Recorder

    engine = create_engine(database_url())
    with Session(engine) as session, session.begin():
        recorder = Recorder(session, config, store)
        for entry, split_task, r in done:
            recorder.episode(r, split_task=split_task, config=entry.config, label=entry.label)
        experiment = str(recorder.experiment_id)
    engine.dispose()
    score = "unscored: ACE_EVALUATOR_DATABASE_URL is not set"
    if url := evaluator_database_url():
        evaluator = create_engine(url)
        with Session(evaluator) as session, session.begin():
            for _, _, r in done:
                score_episode(session, uuid.UUID(r.episode_id))
        evaluator.dispose()
        score = f"{len(done)} episodes scored by the evaluator"
    return {"database": f"experiment {experiment}", "score": score}


def _preflight(config: Any, args: argparse.Namespace) -> bool:
    """Run the connectivity check unless skipped; print failures. True to proceed."""
    if getattr(args, "skip_check", False) or all(m.kind == "mock" for m in config.models.values()):
        return True
    from ace.connectivity import check, report

    result = report(check(config))
    if not result["ok"]:
        print(json.dumps(result, indent=2), file=sys.stderr)
        print("connectivity check failed; fix it or pass --skip-check", file=sys.stderr)
    return bool(result["ok"])


def _protocols(specs: list[str]) -> dict[Arm, Any]:
    """``ARM=FILE`` pairs: a codec source file per evolving arm, hashed like the
    registry hashes a version."""
    from ace.codecs.session import Protocol
    from ace.registry import version_hash

    out: dict[Arm, Any] = {}
    for spec in specs:
        arm, _, path = spec.partition("=")
        source = Path(path).read_text()
        out[Arm(arm)] = Protocol(version_hash(source, {}, None), source)
    return out


def _evolve(args: argparse.Namespace) -> int:
    from ace.agents import FileMemoryStore
    from ace.codecs.runner import CodecRunner
    from ace.db import agent_database_url, database_url, evaluator_database_url
    from ace.evolve import evolve_arm, protocols_from, write
    from ace.matched import entries_for, run_matched
    from ace.store import default_store

    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    evaluator, agent = evaluator_database_url(), agent_database_url()
    if not (os.environ.get("ACE_DATABASE_URL") and evaluator and agent):
        print(
            "evolve needs ACE_DATABASE_URL, ACE_EVALUATOR_DATABASE_URL and "
            "ACE_AGENT_DATABASE_URL: agents and the evaluator run on their own roles",
            file=sys.stderr,
        )
        return 2
    if not _preflight(config, args):
        return 3
    out = args.out / "evolve" / uuid.uuid4().hex[:12]
    store = default_store(args.out / "artifacts")
    runner = CodecRunner()
    reports = [
        evolve_arm(
            config,
            arm,
            owner_url=database_url(),
            evaluator_url=evaluator,
            agent_url=agent,
            store=store,
            runner=runner,
            out=out,
        )
        for arm in args.arms
    ]
    write(out, "evolution.json", reports)
    for r in reports:
        if r["active"]:
            (out / f"protocol-{r['arm']}.py").write_text(r["active"]["source"])
    summary: dict[str, Any] = {
        "evolution": [
            {
                k: r[k]
                for k in ("arm", "experiment_id", "stop_reason", "tokens", "active", "transcripts")
            }
            | {"versions": r["versions"]}
            for r in reports
        ],
        "local": str(out),
    }
    if args.matched:
        done: list[Any] = []
        result = asyncio.run(
            run_matched(
                entries_for(config, protocols=protocols_from(reports)),
                store=store,
                memory=FileMemoryStore(out / "memory"),
                limit=args.limit,
                on_episode=lambda e, t, r: done.append((e, t, r)),
                experiment_id=out.name,
                runner=runner,
            )
        )
        summary["matched"] = {
            "config_hash": config.config_hash(),
            "split": result.split,
            "synthetic": any(m.kind == "mock" for m in config.models.values()),
            "arms": result.report(),
            "budget": result.budget,
            "recorded": _record_matched(config, store, done),
        }
        write(out, "matched.json", summary["matched"])
    print(json.dumps(summary, indent=2, default=str))
    return 0


def _check(args: argparse.Namespace) -> int:
    from ace.connectivity import check, report

    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    result = report(check(config))
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


def _run(args: argparse.Namespace) -> int:
    from ace.agents import FileMemoryStore
    from ace.episode import run_episode
    from ace.recording import persist, summary, write_local
    from ace.store import default_store

    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    if not _preflight(config, args):
        return 3
    seed = args.seed if args.seed is not None else config.seeds[0]
    store = default_store(args.out / "artifacts")
    memory = FileMemoryStore(args.out / "memory")
    experiment_id = str(uuid.uuid4())
    result = asyncio.run(
        run_episode(
            config,
            arm=Arm(args.arm),
            seed=seed,
            store=store,
            memory=memory,
            experiment_id=experiment_id,
        )
    )
    local = write_local(result, args.out)
    recorded: dict[str, str | None] = {"local": str(local), "database": None}
    if os.environ.get("ACE_DATABASE_URL") and not args.no_db:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from ace.db import database_url, evaluator_database_url
        from ace.evaluator.service import score_episode

        engine = create_engine(database_url())
        with Session(engine) as session, session.begin():
            persist(session, config, result, store)
        engine.dispose()
        recorded["database"] = f"run {result.run_id}"
        recorded["score"] = "unscored: ACE_EVALUATOR_DATABASE_URL is not set"
        if url := evaluator_database_url():
            evaluator = create_engine(url)
            with Session(evaluator) as session, session.begin():
                score_episode(session, uuid.UUID(result.episode_id))
            evaluator.dispose()
            recorded["score"] = "scored by the evaluator"
    print(json.dumps(summary(result) | {"recorded": recorded}, indent=2))
    return 0 if result.success else 1


def _worker(args: argparse.Namespace) -> int:
    """Claim pending runs one at a time. A background thread requeues runs whose
    worker died (stale heartbeat) every minute, even while this worker is busy."""
    import threading
    import time
    from datetime import timedelta

    from sqlalchemy import create_engine

    from ace.db import database_url
    from ace.jobs import Worker, recover
    from ace.launch import execute

    engine = create_engine(database_url(), pool_pre_ping=True)
    worker = Worker(engine, execute)
    print(f"worker {worker.worker_id} started", flush=True)
    stop = threading.Event()

    def recovering() -> None:
        while not stop.wait(60):
            try:
                recovered = recover(engine, timedelta(minutes=2))
            except Exception as e:  # keep recovering; the next pass may succeed
                print(f"recovery failed: {type(e).__name__}: {e}", flush=True)
                continue
            if any(recovered.values()):
                print(f"recovered {recovered}", flush=True)

    threading.Thread(target=recovering, name="recover", daemon=True).start()
    try:
        while True:
            ran = asyncio.run(worker.run_once())
            if ran is not None:
                print(f"run {ran} done", flush=True)
            if args.once:
                return 0
            if ran is None:
                time.sleep(args.idle_seconds)
    finally:
        stop.set()


def _analyse(args: argparse.Namespace) -> int:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from ace import analysis
    from ace.db import database_url
    from ace.db import models as m

    with Session(create_engine(database_url())) as s:
        experiment = s.get(m.Experiment, args.experiment_id)
        if experiment is None:
            print(f"no experiment {args.experiment_id}", file=sys.stderr)
            return 2
        rows = analysis.episode_rows(s, experiment.id)
        evolution = analysis.evolution_costs(s, experiment.id)
    if args.command == "report":
        summaries = analysis.summarize(rows, seeds=experiment.config.get("seeds"))
        print(analysis.report_markdown(experiment, rows, summaries, evolution))
    else:
        sys.stdout.write(analysis.to_csv(rows) if args.format == "csv" else analysis.to_jsonl(rows))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        return _run(args)
    if args.command == "matched":
        return _matched(args)
    if args.command == "runtime":
        return _runtime(args)
    if args.command == "check":
        return _check(args)
    if args.command == "evolve":
        return _evolve(args)
    if args.command == "openapi":
        from ace import web

        print(json.dumps(web.app.openapi(), indent=2, sort_keys=True))
        return 0
    if args.command == "worker":
        return _worker(args)
    if args.command in ("report", "export"):
        return _analyse(args)
    build_parser().print_help()
    return 0
