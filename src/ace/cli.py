"""Command-line entry point."""

import argparse
import asyncio
import json
import os
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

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
    return parser


def _run(args: argparse.Namespace) -> int:
    from ace.agents import FileMemoryStore
    from ace.episode import run_episode
    from ace.recording import persist, summary, write_local
    from ace.store import FileStore

    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    seed = args.seed if args.seed is not None else config.seeds[0]
    store = FileStore(args.out / "artifacts")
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


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        return _run(args)
    build_parser().print_help()
    return 0
