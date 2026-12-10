"""The REST API: experiments, runs, protocols, traces, comparisons and exports.

Three credentials, kept apart (bearer tokens from the environment):

- ``ACE_ADMIN_TOKEN``: operators. Everything below except evaluator data.
- ``ACE_EVALUATOR_TOKEN``: the evaluator's own views (evaluations with evidence).
- ``ACE_AGENT_TOKEN``: agent-scoped views only, which never fetch private
  evaluation data (scores, answers, evaluation details, traces).

An agent token is refused (403) by every administrator and evaluator endpoint.
The spec is served at ``/openapi.json`` and kept in ``docs/openapi.json``.
"""

import asyncio
import difflib
import hmac
import os
import uuid
from collections.abc import Callable
from datetime import datetime
from functools import lru_cache
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from ace import analysis
from ace.config import ConfigError, parse_config
from ace.db import database_url, evaluator_database_url, shared_engine
from ace.db import models as m
from ace.registry import Registry
from ace.store import ArtifactError, DbStore

Role = Literal["admin", "evaluator", "agent"]
TOKENS = {
    "admin": "ACE_ADMIN_TOKEN",
    "evaluator": "ACE_EVALUATOR_TOKEN",
    "agent": "ACE_AGENT_TOKEN",
}


SESSION_COOKIE = "ace_session"


def caller(
    authorization: Annotated[str | None, Header()] = None,
    ace_session: Annotated[str | None, Cookie()] = None,
) -> Role:
    """The role whose token was presented, as a bearer header or (the dashboard)
    the session cookie; 401 without a valid one."""
    if authorization and authorization.startswith("Bearer "):
        presented = authorization.removeprefix("Bearer ").encode()
    elif ace_session:
        presented = ace_session.encode()
    else:
        raise HTTPException(401, "a bearer token is required")
    for role, env in TOKENS.items():
        expected = os.environ.get(env, "")
        if expected and hmac.compare_digest(presented, expected.encode()):
            return role  # type: ignore[return-value]
    raise HTTPException(401, "unknown token")


def require(*roles: Role) -> Callable[[Role], Role]:
    def check(role: Annotated[Role, Depends(caller)]) -> Role:
        if role not in roles:
            raise HTTPException(403, f"not allowed for the {role} role")
        return role

    return check


Admin = Depends(require("admin"))
EvaluatorOrAdmin = Depends(require("evaluator", "admin"))
Agent = Depends(require("agent"))


@lru_cache(maxsize=1)
def owner_engine() -> Engine:
    return shared_engine(database_url())


@lru_cache(maxsize=1)
def evaluator_engine() -> Engine | None:
    url = evaluator_database_url()
    return shared_engine(url) if url else None


@lru_cache(maxsize=1)
def agent_engine() -> Engine | None:
    """The agent role's connection (``ace_agent``): it cannot read answers, scores
    or evaluations, so agent views cannot fetch them even by mistake."""
    from ace.db import agent_database_url

    url = agent_database_url()
    return shared_engine(url) if url else None


def session() -> Session:
    return Session(owner_engine())


router = APIRouter(prefix="/api")


class ExperimentIn(BaseModel):
    config: dict[str, Any]


def _get(s: Session, model: Any, ident: uuid.UUID) -> Any:
    row = s.get(model, ident)
    if row is None:
        raise HTTPException(404, f"no {model.__tablename__[:-1]} {ident}")
    return row


@router.get("/experiments", dependencies=[Admin])
def list_experiments() -> list[dict[str, Any]]:
    with session() as s:
        rows = s.scalars(select(m.Experiment).order_by(m.Experiment.created_at.desc()).limit(200))
        return [
            {
                "id": str(e.id),
                "name": e.name,
                "config_hash": e.config_hash,
                "created_at": e.created_at.isoformat(),
                "synthetic": any(
                    v.get("kind") == "mock" for v in e.config.get("models", {}).values()
                ),
            }
            for e in rows
        ]


@router.post("/experiments", dependencies=[Admin], status_code=201)
def create_experiment(body: ExperimentIn) -> dict[str, str]:
    try:
        config = parse_config(body.config)
    except ConfigError as e:
        raise HTTPException(422, str(e)) from None
    with session() as s, s.begin():
        exp = m.Experiment(
            id=uuid.uuid4(),
            name=config.name,
            config=config.resolved(),
            config_hash=config.config_hash(),
        )
        s.add(exp)
    return {"id": str(exp.id), "config_hash": exp.config_hash}


@router.get("/experiments/{experiment_id}", dependencies=[Admin])
def get_experiment(experiment_id: uuid.UUID) -> dict[str, Any]:
    with session() as s:
        e = _get(s, m.Experiment, experiment_id)
        runs = s.scalars(
            select(m.Run).where(m.Run.experiment_id == e.id).order_by(m.Run.created_at)
        )
        pops = s.scalars(select(m.Population).where(m.Population.experiment_id == e.id))
        return {
            "id": str(e.id),
            "name": e.name,
            "config": e.config,
            "config_hash": e.config_hash,
            "runs": [
                {
                    "id": str(r.id),
                    "label": analysis.label_of(r),
                    "arm": r.arm,
                    "seed": r.seed,
                    "status": r.status,
                    "error": r.error,
                }
                for r in runs
            ],
            "populations": [{"id": str(p.id), "name": p.name} for p in pops],
        }


@router.get("/experiments/{experiment_id}/comparison", dependencies=[Admin])
def comparison(experiment_id: uuid.UUID, reference: str | None = None) -> dict[str, Any]:
    with session() as s:
        e = _get(s, m.Experiment, experiment_id)
        seeds = e.config.get("seeds")
        rows = analysis.episode_rows(s, experiment_id)
        evolution = analysis.evolution_costs(s, experiment_id)
    return {
        "arms": analysis.summaries_json(analysis.summarize(rows, reference, seeds)),
        "evolution": evolution,
        "generalization": analysis.generalization(rows),
        "robustness": analysis.robustness(rows, seeds),
        "observer": analysis.observer(rows, seeds),
        "transfer": analysis.transfer(rows, seeds),
    }


@router.get(
    "/experiments/{experiment_id}/report.md", dependencies=[Admin], response_class=PlainTextResponse
)
def report(experiment_id: uuid.UUID) -> str:
    with session() as s:
        e = _get(s, m.Experiment, experiment_id)
        rows = analysis.episode_rows(s, experiment_id)
        evolution = analysis.evolution_costs(s, experiment_id)
    return analysis.report_markdown(
        e, rows, analysis.summarize(rows, seeds=e.config.get("seeds")), evolution
    )


@router.get(
    "/experiments/{experiment_id}/export.{fmt}",
    dependencies=[Admin],
    response_class=PlainTextResponse,
)
def export(experiment_id: uuid.UUID, fmt: Literal["csv", "jsonl"]) -> str:
    with session() as s:
        _get(s, m.Experiment, experiment_id)
        rows = analysis.episode_rows(s, experiment_id)
    return analysis.to_csv(rows) if fmt == "csv" else analysis.to_jsonl(rows)


@router.get("/runs/{run_id}", dependencies=[Admin])
def get_run(run_id: uuid.UUID) -> dict[str, Any]:
    with session() as s:
        r = _get(s, m.Run, run_id)
        episodes = s.scalars(
            select(m.Episode).where(m.Episode.run_id == r.id).order_by(m.Episode.started_at)
        )
        gens = s.scalars(
            select(m.Generation).where(m.Generation.run_id == r.id).order_by(m.Generation.number)
        )
        return {
            "id": str(r.id),
            "experiment_id": str(r.experiment_id),
            "label": analysis.label_of(r),
            "arm": r.arm,
            "seed": r.seed,
            "status": r.status,
            "error": r.error,
            "cancel_requested": r.cancel_requested,
            "episodes": [{"id": str(e.id), "task_id": str(e.task_id)} for e in episodes],
            "generations": [
                {
                    "number": g.number,
                    "stop_reason": g.stop_reason,
                    "decisions": g.record.get("decisions"),
                    "spend": g.record.get("spend"),
                    "active_before": str(g.active_before_id) if g.active_before_id else None,
                    "active_after": str(g.active_after_id) if g.active_after_id else None,
                }
                for g in gens
            ],
        }


def _trace(s: Session, episode: m.Episode) -> dict[str, Any]:
    if episode.trace_artifact_hash is None:
        raise HTTPException(404, "this episode has no stored trace")
    import json

    try:
        return dict(json.loads(DbStore(owner_engine()).get(episode.trace_artifact_hash)))
    except ArtifactError:
        raise HTTPException(404, "the trace artifact is not in the durable store") from None


@router.get("/episodes/{episode_id}/trace", dependencies=[Admin])
def trace(episode_id: uuid.UUID) -> dict[str, Any]:
    """Messages raw (as sent, with wire bytes) and decoded (what the receiver saw),
    side by side, with the action. The answer is never part of a trace."""
    with session() as s:
        e = _get(s, m.Episode, episode_id)
        t = _trace(s, e)
    receiver_view = next(
        (c for c in t.get("receiver_context") or [] if c.get("role") == "user"), None
    )
    return {
        "episode_id": str(episode_id),
        "arm": t["arm"],
        "seed": t["seed"],
        "task": t["task"],
        "messages": [
            {
                "seq": msg["seq"],
                "raw": msg["text"],
                "raw_bytes": msg["raw_bytes"],
                "wire_bytes": msg["wire_bytes"],
                "framing_bytes": msg["framing_bytes"],
                "codec": msg["codec"],
                "outcome": msg["outcome"],
            }
            for msg in t["messages"]
        ],
        "decoded": receiver_view.get("content") if receiver_view else None,
        "action": t["action"],
        "stop": t["stop"],
    }


@router.post("/episodes/{episode_id}/replay", dependencies=[Admin])
def replay(episode_id: uuid.UUID) -> dict[str, Any]:
    """Re-run the episode from its trace with scripted replies; the answer is read
    by the evaluator's credentials, never returned."""
    from ace.agents import FileMemoryStore
    from ace.config import parse_config as parse
    from ace.replay import replay_episode

    ev = evaluator_engine()
    if ev is None:
        raise HTTPException(503, "replay needs the evaluator's database credentials")
    with session() as s:
        e = _get(s, m.Episode, episode_id)
        run = _get(s, m.Run, e.run_id)
        exp = _get(s, m.Experiment, run.experiment_id)
        if e.trace_artifact_hash is None:
            raise HTTPException(404, "this episode has no stored trace")
        trace_hash, config, task_id = e.trace_artifact_hash, parse(exp.config), e.task_id
    with Session(ev) as es:
        answer = es.scalar(select(m.TaskAnswer.answer).where(m.TaskAnswer.task_id == task_id))
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        r = asyncio.run(
            replay_episode(
                config,
                trace_hash,
                store=DbStore(owner_engine()),
                memory=FileMemoryStore(Path(tmp)),
                answer=answer or {},
            )
        )
    return {
        "episode_id": str(episode_id),
        "faithful": r.faithful,
        "messages_match": r.messages_match,
        "action_match": r.action_match,
    }


@router.get("/populations/{population_id}/lineage", dependencies=[Admin])
def lineage(population_id: uuid.UUID) -> dict[str, Any]:
    """Every version with its parent, status and evaluation decisions."""
    with session() as s:
        _get(s, m.Population, population_id)
        versions = list(
            s.scalars(
                select(m.ProtocolVersion)
                .where(m.ProtocolVersion.population_id == population_id)
                .order_by(m.ProtocolVersion.created_at)
            )
        )
        active = Registry(s, DbStore(owner_engine())).active(population_id)
        evals = {
            ev.protocol_version_id: ev.decision
            for ev in s.scalars(
                select(m.Evaluation).where(
                    m.Evaluation.protocol_version_id.in_([v.id for v in versions])
                )
            )
        }
        return {
            "active": str(active) if active else None,
            "versions": [
                {
                    "id": str(v.id),
                    "version": v.version_hash,
                    "parent": str(v.parent_id) if v.parent_id else None,
                    "status": v.status,
                    "rationale": v.rationale,
                    "decision": evals.get(v.id),
                    "created_at": v.created_at.isoformat(),
                }
                for v in versions
            ],
        }


@router.get("/protocols/{version_id}", dependencies=[Admin])
def protocol(version_id: uuid.UUID) -> dict[str, Any]:
    """A version's source and its unified diff against its parent."""
    with session() as s:
        v = _get(s, m.ProtocolVersion, version_id)
        store = DbStore(owner_engine())
        try:
            source = store.get(v.source_artifact_hash).decode()
            parent = (
                store.get(_get(s, m.ProtocolVersion, v.parent_id).source_artifact_hash).decode()
                if v.parent_id
                else ""
            )
        except ArtifactError:
            raise HTTPException(404, "the source artifact is not in the durable store") from None
        diff = "".join(
            difflib.unified_diff(
                parent.splitlines(keepends=True),
                source.splitlines(keepends=True),
                "parent",
                v.version_hash[:12],
            )
        )
        return {
            "id": str(v.id),
            "version": v.version_hash,
            "status": v.status,
            "rationale": v.rationale,
            "source": source,
            "diff": diff,
        }


@router.get("/evaluations", dependencies=[EvaluatorOrAdmin])
def evaluations(population_id: uuid.UUID) -> list[dict[str, Any]]:
    """Evaluation records with their evidence: evaluator and operators only."""
    with session() as s:
        rows = s.execute(
            select(m.Evaluation, m.ProtocolVersion.version_hash)
            .join(m.ProtocolVersion, m.ProtocolVersion.id == m.Evaluation.protocol_version_id)
            .where(m.ProtocolVersion.population_id == population_id)
            .order_by(m.Evaluation.created_at)
        ).all()
        return [
            {
                "id": str(ev.id),
                "version": h,
                "decision": ev.decision,
                "accuracy": ev.accuracy,
                "details": ev.details,
            }
            for ev, h in rows
        ]


@router.get("/approvals", dependencies=[Admin])
def approvals() -> list[dict[str, Any]]:
    """Evaluations waiting for an operator (``promotion.manual_approval``): the
    evaluator found the candidate worth promoting and holds it until approved."""
    with session() as s:
        rows = s.execute(
            select(m.Evaluation, m.ProtocolVersion, m.Population)
            .join(m.ProtocolVersion, m.ProtocolVersion.id == m.Evaluation.protocol_version_id)
            .join(m.Population, m.Population.id == m.ProtocolVersion.population_id)
            .where(m.Evaluation.decision == "pending")
            .order_by(m.Evaluation.created_at)
        ).all()
        decided = set(
            s.scalars(
                select(m.OperatorDecision.evaluation_id).where(
                    m.OperatorDecision.evaluation_id.in_([ev.id for ev, _, _ in rows])
                )
            )
        )
        return [
            {
                "evaluation_id": str(ev.id),
                "version_id": str(v.id),
                "version": v.version_hash,
                "population_id": str(p.id),
                "population": p.name,
                "experiment_id": str(p.experiment_id),
                "accuracy": ev.accuracy,
                "reasons": ev.details.get("reasons", []),
                "objectives": ev.details.get("objectives", {}),
                "weighted_improvement": ev.details.get("weighted_improvement"),
                "created_at": ev.created_at.isoformat(),
                "operator_decided": ev.id in decided,
            }
            for ev, v, p in rows
        ]


class DecisionIn(BaseModel):
    decision: Literal["approve", "decline"]
    note: str = Field(default="", max_length=2000)


@router.post("/evaluations/{evaluation_id}/decision", dependencies=[Admin])
def decide(evaluation_id: uuid.UUID, body: DecisionIn) -> dict[str, Any]:
    """Approve or decline a pending promotion. The operator only records the
    decision; the evaluator then acts on it in its own transaction (activating the
    version, or rejecting it). The operator never activates anything directly."""
    from ace.evaluator.candidates import apply_operator_decision
    from ace.evaluator.promotion import PromotionRefused

    engine = evaluator_engine()
    if engine is None:
        raise HTTPException(503, "approvals need the evaluator's database credentials")
    with session() as s, s.begin():
        ev = s.get(m.Evaluation, evaluation_id)
        if ev is None or ev.decision != "pending":
            raise HTTPException(409, "no pending evaluation with that id")
        if s.scalar(
            select(m.OperatorDecision.id).where(m.OperatorDecision.evaluation_id == evaluation_id)
        ):
            raise HTTPException(409, "this evaluation already has an operator decision")
        s.add(
            m.OperatorDecision(
                id=uuid.uuid4(),
                evaluation_id=evaluation_id,
                decision=body.decision,
                operator="operator",
                note=body.note,
            )
        )
    try:
        with Session(engine) as es, es.begin():
            outcome = apply_operator_decision(es, evaluation_id)
    except PromotionRefused as e:
        raise HTTPException(409, str(e)) from None
    return {"evaluation_id": str(evaluation_id), "decision": outcome}


@router.get("/agent/protocols/{version_hash}", dependencies=[Agent])
def agent_protocol(version_hash: str, population_id: uuid.UUID) -> dict[str, Any]:
    """The agent-scoped protocol view: what ``inspect_protocol`` shows, nothing of
    evaluations, scores or answers."""
    engine = agent_engine()
    if engine is None:
        raise HTTPException(503, "agent views need the agent role's database credentials")
    with Session(engine) as s:
        v = s.scalar(
            select(m.ProtocolVersion).where(
                m.ProtocolVersion.population_id == population_id,
                m.ProtocolVersion.version_hash == version_hash,
            )
        )
        if v is None:
            raise HTTPException(404, "no such protocol version in that population")
        try:
            source = DbStore(owner_engine()).get(v.source_artifact_hash).decode()
        except ArtifactError:
            raise HTTPException(404, "the source artifact is not in the durable store") from None
        return {
            "version": v.version_hash,
            "status": v.status,
            "schema": v.schema,
            "rationale": v.rationale,
            "source": source,
        }


class LaunchIn(BaseModel):
    config: dict[str, Any]
    labels: list[str] | None = None
    limit: int | None = None
    split: Literal["train", "validation"] = "validation"


@router.post("/experiments/launch", dependencies=[Admin], status_code=201)
def launch_experiment(body: LaunchIn) -> dict[str, Any]:
    """Register an experiment and queue one run per arm label and seed; a worker
    (``ace worker``) executes them."""
    from ace.launch import launch

    try:
        config = parse_config(body.config)
        experiment_id = launch(
            owner_engine(), config, labels=body.labels, limit=body.limit, split=body.split
        )
    except (ConfigError, ValueError) as e:
        raise HTTPException(422, str(e)) from None
    return {"id": str(experiment_id)}


@router.post("/runs/{run_id}/{action}", dependencies=[Admin])
def control(
    run_id: uuid.UUID, action: Literal["pause", "resume", "cancel", "retry"]
) -> dict[str, str]:
    """Pause, resume or cancel a run (takes effect between episodes or
    generations), or retry a failed one (it resumes without repeating recorded
    tasks). Every action is recorded in the run's events."""
    from ace import jobs

    with session() as s:
        _get(s, m.Run, run_id)
    do = {
        "pause": jobs.request_pause,
        "resume": jobs.request_resume,
        "cancel": jobs.request_cancel,
        "retry": jobs.request_retry,
    }
    return {"status": do[action](owner_engine(), run_id)}


@router.post("/experiments/{experiment_id}/control/{action}", dependencies=[Admin])
def control_experiment(
    experiment_id: uuid.UUID, action: Literal["pause", "resume", "cancel", "retry"]
) -> dict[str, Any]:
    """Apply a run action to every run of the experiment it applies to: pause or
    cancel the unfinished runs, resume the held ones, retry the failed ones.
    Returns how many runs were touched, by their status afterwards."""
    from ace import jobs

    with session() as s:
        _get(s, m.Experiment, experiment_id)
    counts = jobs.control_experiment(owner_engine(), experiment_id, action)
    return {"runs": sum(counts.values()), "statuses": counts}


MESSAGE_PREVIEW = 96
"""Wire bytes shown per message, as hex, when the codec is not plain text."""


@router.get("/experiments/{experiment_id}/messages", dependencies=[Admin])
def experiment_messages(
    experiment_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    since: datetime | None = None,
) -> list[dict[str, Any]]:
    """The experiment's newest messages, newest first: what each sender meant, and
    what crossed the wire (text, or hex for an encoded frame). A message is stored
    when its episode is recorded, so it appears once its episode finishes. With
    ``since``, only messages recorded after that time. The answer is never part of
    a message."""
    import json

    from ace.launch import run_label

    with session() as s:
        _get(s, m.Experiment, experiment_id)
        query = (
            select(m.Message, m.Episode, m.Run)
            .join(m.Episode, m.Message.episode_id == m.Episode.id)
            .join(m.Run, m.Episode.run_id == m.Run.id)
            .where(m.Run.experiment_id == experiment_id)
        )
        if since is not None:
            query = query.where(m.Message.created_at > since)
        rows = s.execute(query.order_by(m.Message.created_at.desc()).limit(limit)).all()
        store = DbStore(owner_engine())
        meanings: dict[uuid.UUID, dict[int, str]] = {}
        out = []
        for msg, episode, run in rows:
            if episode.id not in meanings:
                meanings[episode.id] = {}
                if episode.trace_artifact_hash is not None:
                    try:
                        t = json.loads(store.get(episode.trace_artifact_hash))
                        meanings[episode.id] = {x["seq"]: x["text"] for x in t["messages"]}
                    except (ArtifactError, KeyError, ValueError):
                        pass
            try:
                payload = store.get(msg.payload_artifact_hash)
            except ArtifactError:
                payload = b""
            text_codec = msg.codec == "text"
            out.append(
                {
                    "id": str(msg.id),
                    "at": msg.created_at.isoformat(),
                    "run_id": str(run.id),
                    "label": run_label(run),
                    "seed": run.seed,
                    "episode_id": str(episode.id),
                    "seq": msg.seq,
                    "codec": msg.codec,
                    "outcome": msg.outcome,
                    "raw_bytes": msg.raw_bytes,
                    "wire_bytes": msg.wire_bytes,
                    "meaning": meanings[episode.id].get(msg.seq),
                    "wire": (
                        payload.decode("utf-8", errors="replace")
                        if text_codec
                        else payload[:MESSAGE_PREVIEW].hex(" ")
                    ),
                    "wire_truncated": not text_codec and len(payload) > MESSAGE_PREVIEW,
                }
            )
        return out


@router.get("/runs/{run_id}/events", dependencies=[Admin])
def run_events(run_id: uuid.UUID) -> list[dict[str, Any]]:
    with session() as s:
        _get(s, m.Run, run_id)
        rows = s.scalars(
            select(m.RunEvent).where(m.RunEvent.run_id == run_id).order_by(m.RunEvent.id)
        )
        return [
            {"id": e.id, "kind": e.kind, "detail": e.detail, "at": e.created_at.isoformat()}
            for e in rows
        ]


@router.get("/experiments/{experiment_id}/progress", dependencies=[Admin])
def experiment_progress(experiment_id: uuid.UUID) -> list[dict[str, Any]]:
    from ace.launch import progress

    with session() as s:
        _get(s, m.Experiment, experiment_id)
        return progress(s, experiment_id)


TERMINAL = {"succeeded", "failed", "cancelled"}


@router.get("/experiments/{experiment_id}/events", dependencies=[Admin])
async def experiment_events(experiment_id: uuid.UUID, interval: float = 1.0) -> StreamingResponse:
    """Server-sent events: a ``progress`` event with every run's state whenever it
    changes; the stream ends once every run has finished."""
    import json

    from ace.launch import progress

    def snapshot() -> list[dict[str, Any]]:
        with session() as s:
            _get(s, m.Experiment, experiment_id)
            return progress(s, experiment_id)

    first = await asyncio.to_thread(snapshot)  # 404 before the stream starts

    async def stream() -> Any:
        last, current = None, first
        while True:
            if current != last:
                yield f"event: progress\ndata: {json.dumps(current)}\n\n"
                last = current
            if current and all(r["status"] in TERMINAL for r in current):
                yield "event: done\ndata: {}\n\n"
                return
            await asyncio.sleep(max(0.2, interval))
            current = await asyncio.to_thread(snapshot)

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )


class VariantsIn(BaseModel):
    labels: list[str] | None = None
    probes: list[str] = []
    """``corrupt:<rate>`` or ``version_mismatch``."""
    final_test: bool = False
    limit: int | None = None
    observer_examples: int | None = None
    """Queue an observer per run, taught by this many of its messages."""
    transfer: list[tuple[str, str]] = []
    """(sender model, receiver model) pairs: hand each run's protocol to new agents."""
    models: dict[str, dict[str, Any]] | None = None
    """Model endpoints to add for transfer (config ``models`` entries, no keys)."""


@router.post("/experiments/{experiment_id}/variants", dependencies=[Admin], status_code=201)
def variants(experiment_id: uuid.UUID, body: VariantsIn) -> dict[str, Any]:
    """Queue probe and final-test variants of the experiment's finished runs
    (``ace.launch.launch_variants``). The final test freezes the base runs."""
    from ace.launch import launch_variants
    from ace.probes import Probe

    with session() as s:
        _get(s, m.Experiment, experiment_id)
    try:
        probes = [Probe.parse(p) for p in body.probes]
        runs = launch_variants(
            owner_engine(),
            experiment_id,
            labels=body.labels,
            probes=probes,
            final_test=body.final_test,
            limit=body.limit,
            observer_examples=body.observer_examples,
            transfer=[(a, b) for a, b in body.transfer],
            models=body.models,
        )
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return {"runs": [str(r) for r in runs]}
