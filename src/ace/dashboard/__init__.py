"""The operator dashboard: server-rendered pages (Jinja2, autoescaped) over the same
data as the REST API, with live updates over server-sent events and Plotly charts.

Sign-in stores the operator token in an HttpOnly, SameSite=Strict cookie, which the
API accepts for the operator role only. Agent-written text (rationales, codec
sources, messages) is always escaped. Agent-scoped views are not part of the
dashboard: agents only ever see ``/api/agent/...``.
"""

import hmac
import json
import os
import uuid
from pathlib import Path
from typing import Annotated, Any

import yaml
from fastapi import APIRouter, Cookie, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from ace import analysis, api
from ace.api import SESSION_COOKIE
from ace.config import ConfigError, parse_config
from ace.db import models as m

HERE = Path(__file__).parent
EXAMPLES = Path(os.environ.get("ACE_EXAMPLES_DIR", HERE.parent.parent.parent / "examples"))
templates = Jinja2Templates(directory=HERE / "templates")
router = APIRouter(prefix="/ui", include_in_schema=False)

STATUS_COLORS = {
    "active": "#1a7f37",
    "retired": "#0969da",
    "candidate": "#8c959f",
    "rejected": "#cf222e",
    "quarantined": "#bc4c00",
}


def _signed_in(token: str | None) -> bool:
    expected = os.environ.get("ACE_ADMIN_TOKEN", "")
    return bool(token and expected and hmac.compare_digest(token.encode(), expected.encode()))


def _page(request: Request, template: str, **context: Any) -> HTMLResponse:
    return templates.TemplateResponse(request, template, context)


def _login() -> RedirectResponse:
    return RedirectResponse("/ui/login", status_code=303)


Session_ = Annotated[str | None, Cookie(alias=SESSION_COOKIE)]


@router.get("/login")
def login_form(request: Request) -> HTMLResponse:
    return _page(request, "login.html", error=None)


@router.post("/login")
def login(request: Request, token: Annotated[str, Form()]) -> Response:
    if not _signed_in(token):
        return _page(request, "login.html", error="That is not the operator token.")
    response = RedirectResponse("/ui", status_code=303)
    response.set_cookie(
        SESSION_COOKIE, token, httponly=True, secure=True, samesite="strict", max_age=12 * 3600
    )
    return response


@router.post("/logout")
def logout() -> Response:
    response = _login()
    response.delete_cookie(SESSION_COOKIE)
    return response


@router.get("")
def experiments(request: Request, session: Session_ = None) -> Response:
    if not _signed_in(session):
        return _login()
    with api.session() as s:
        rows = list(
            s.scalars(select(m.Experiment).order_by(m.Experiment.created_at.desc()).limit(200))
        )
        counts: dict[uuid.UUID, dict[str, int]] = {}
        for run in s.scalars(select(m.Run).where(m.Run.experiment_id.in_([e.id for e in rows]))):
            c = counts.setdefault(run.experiment_id, {})
            c[run.status] = c.get(run.status, 0) + 1
    items = [
        {
            "id": e.id,
            "name": e.name,
            "created": e.created_at.strftime("%Y-%m-%d %H:%M"),
            "synthetic": any(v.get("kind") == "mock" for v in e.config.get("models", {}).values()),
            "family": e.config.get("task", {}).get("family"),
            "runs": counts.get(e.id, {}),
        }
        for e in rows
    ]
    return _page(request, "experiments.html", experiments=items)


def _examples() -> dict[str, str]:
    if not EXAMPLES.is_dir():
        return {}
    return {p.name: p.read_text() for p in sorted(EXAMPLES.glob("*.yaml"))}


@router.get("/new")
def new_form(request: Request, example: str | None = None, session: Session_ = None) -> Response:
    if not _signed_in(session):
        return _login()
    examples = _examples()
    chosen = example if example in examples else next(iter(examples), None)
    return _page(
        request,
        "new.html",
        examples=list(examples),
        chosen=chosen,
        config_text=examples.get(chosen, "") if chosen else "",
        error=None,
        labels="",
        limit="",
    )


@router.post("/new")
def create(
    request: Request,
    config_text: Annotated[str, Form()],
    labels: Annotated[str, Form()] = "",
    limit: Annotated[str, Form()] = "",
    split: Annotated[str, Form()] = "validation",
    session: Session_ = None,
) -> Response:
    """Create the experiment and start its runs (queued for the workers)."""
    if not _signed_in(session):
        return _login()
    from ace.launch import launch

    chosen = [x.strip() for x in labels.split(",") if x.strip()] or None
    try:
        raw = yaml.safe_load(config_text)
        if not isinstance(raw, dict):
            raise ConfigError("the config must be a YAML mapping")
        config = parse_config(raw)
        n = int(limit) if limit.strip() else None
        if split not in ("train", "validation"):
            raise ValueError("split must be train or validation")
        eid = launch(api.owner_engine(), config, labels=chosen, limit=n, split=split)  # type: ignore[arg-type]
    except (ConfigError, ValueError, yaml.YAMLError) as e:
        return _page(
            request,
            "new.html",
            examples=list(_examples()),
            chosen=None,
            config_text=config_text,
            error=str(e),
            labels=labels,
            limit=limit,
        )
    return RedirectResponse(f"/ui/experiments/{eid}", status_code=303)


def _charts(summaries: list[analysis.ArmSummary]) -> dict[str, Any]:
    """Chart data for Plotly: Pareto views (resource against accuracy) and the
    score breakdown, each arm with its confidence interval where computed."""

    def err(a: analysis.ArmSummary) -> tuple[float | None, float | None]:
        if a.accuracy is None or a.accuracy_ci is None:
            return None, None
        return a.accuracy_ci[1] - a.accuracy, a.accuracy - a.accuracy_ci[0]

    arms = []
    for a in summaries:
        plus, minus = err(a)
        s_plus = s_minus = None
        if a.success_rate is not None and a.success_ci is not None:
            s_plus, s_minus = a.success_ci[1] - a.success_rate, a.success_rate - a.success_ci[0]
        arms.append(
            {
                "label": a.label,
                "accuracy": a.accuracy,
                "accuracy_plus": plus,
                "accuracy_minus": minus,
                "success": a.success_rate,
                "success_plus": s_plus,
                "success_minus": s_minus,
                "bytes": a.mean_amortized_bytes,
                "tokens": a.tokens_per_success,
                "latency": a.latency["p50"],
                "pareto": bool(a.pareto_optimal),
            }
        )
    return {"arms": arms}


@router.get("/experiments/{experiment_id}")
def experiment(
    request: Request,
    experiment_id: uuid.UUID,
    session: Session_ = None,
    queued: int | None = None,
    error: str | None = None,
) -> Response:
    if not _signed_in(session):
        return _login()
    from ace.launch import progress

    with api.session() as s:
        e = s.get(m.Experiment, experiment_id)
        if e is None:
            return _page(request, "missing.html", what=f"experiment {experiment_id}")
        runs = progress(s, experiment_id)
        rows = analysis.episode_rows(s, experiment_id)
        populations = list(
            s.scalars(
                select(m.Population)
                .where(m.Population.experiment_id == experiment_id)
                .order_by(m.Population.name)
            )
        )
        with_versions = set(
            s.scalars(
                select(m.ProtocolVersion.population_id).where(
                    m.ProtocolVersion.population_id.in_([p.id for p in populations])
                )
            )
        )
    summaries = analysis.summarize(rows, seeds=e.config.get("seeds"))
    models = e.config.get("models", {})
    return _page(
        request,
        "experiment.html",
        e=e,
        synthetic=any(v.get("kind") == "mock" for v in models.values()),
        models=models,
        runs=runs,
        summaries=summaries,
        charts=json.dumps(_charts(summaries)),
        populations=[p for p in populations if p.id in with_versions],
        episodes=len(rows),
        scored=sum(r["scored"] for r in rows),
        queued=queued,
        error=error,
    )


def _csv(text: str) -> list[str]:
    return [x.strip() for x in text.split(",") if x.strip()]


def _count(text: str, what: str) -> int | None:
    if not text.strip():
        return None
    try:
        n = int(text)
    except ValueError:
        raise ValueError(f"{what} must be a whole number") from None
    if n < 1:
        raise ValueError(f"{what} must be at least 1")
    return n


@router.post("/experiments/{experiment_id}/variants")
def queue_variants(
    experiment_id: uuid.UUID,
    labels: Annotated[str, Form()] = "",
    final_test: Annotated[bool, Form()] = False,
    limit: Annotated[str, Form()] = "",
    version_mismatch: Annotated[bool, Form()] = False,
    corrupt: Annotated[str, Form()] = "",
    observer_examples: Annotated[str, Form()] = "",
    transfer: Annotated[str, Form()] = "",
    session: Session_ = None,
) -> Response:
    """Queue variants of the experiment's finished runs (``POST
    /api/experiments/{id}/variants``): the sealed final test, probes, an observer,
    transfer to new agents."""
    if not _signed_in(session):
        return _login()
    from urllib.parse import quote

    from fastapi import HTTPException
    from pydantic import ValidationError

    back = f"/ui/experiments/{experiment_id}"
    try:
        probes = ["version_mismatch"] if version_mismatch else []
        probes += [f"corrupt:{rate}" for rate in _csv(corrupt)]
        pairs = []
        for pair in _csv(transfer):
            sender, sep, receiver = pair.partition(">")
            if not sep or not sender.strip() or not receiver.strip():
                raise ValueError(f"transfer pair {pair!r} is not sender>receiver")
            pairs.append((sender.strip(), receiver.strip()))
        body = api.VariantsIn(
            labels=_csv(labels) or None,
            probes=probes,
            final_test=final_test,
            limit=_count(limit, "tasks per run"),
            observer_examples=_count(observer_examples, "observer examples"),
            transfer=pairs,
        )
        if not (body.final_test or body.probes or body.observer_examples or body.transfer):
            raise ValueError("choose at least one variant")
        runs = api.variants(experiment_id, body)["runs"]
    except (HTTPException, ValidationError, ValueError) as e:
        detail = str(e.detail) if isinstance(e, HTTPException) else str(e)
        return RedirectResponse(f"{back}?error={quote(detail)}", status_code=303)
    return RedirectResponse(f"{back}?queued={len(runs)}", status_code=303)


@router.get("/experiments/{experiment_id}/messages")
def messages(request: Request, experiment_id: uuid.UUID, session: Session_ = None) -> Response:
    if not _signed_in(session):
        return _login()
    with api.session() as s:
        e = s.get(m.Experiment, experiment_id)
        if e is None:
            return _page(request, "missing.html", what=f"experiment {experiment_id}")
        name = e.name
    return _page(request, "messages.html", experiment_id=experiment_id, name=name)


@router.get("/runs/{run_id}")
def run(request: Request, run_id: uuid.UUID, session: Session_ = None) -> Response:
    if not _signed_in(session):
        return _login()
    with api.session() as s:
        r = s.get(m.Run, run_id)
        if r is None:
            return _page(request, "missing.html", what=f"run {run_id}")
        episodes = s.execute(
            select(m.Episode.id, m.Episode.started_at, m.Score.accuracy, m.Score.success)
            .outerjoin(m.Score, m.Score.episode_id == m.Episode.id)
            .where(m.Episode.run_id == run_id)
            .order_by(m.Episode.started_at)
        ).all()
    detail = api.get_run(run_id)
    return _page(
        request,
        "run.html",
        r=detail,
        experiment_id=r.experiment_id,
        events=api.run_events(run_id),
        episodes=episodes,
    )


def _layout(versions: list[dict[str, Any]]) -> dict[str, Any]:
    """Positions for the lineage graph: x is creation order, y is depth."""
    by_id = {v["id"]: v for v in versions}
    depth: dict[str, int] = {}

    def d(vid: str) -> int:
        if vid not in depth:
            parent = by_id[vid]["parent"]
            depth[vid] = 0 if parent is None or parent not in by_id else d(parent) + 1
        return depth[vid]

    nodes = [
        {
            "id": v["id"],
            "x": i,
            "y": d(v["id"]),
            "status": v["status"],
            "decision": v["decision"],
            "label": v["version"][:8],
            "color": STATUS_COLORS.get(v["status"], "#8c959f"),
        }
        for i, v in enumerate(versions)
    ]
    pos = {n["id"]: n for n in nodes}
    edges = [
        {"from": pos[v["parent"]], "to": pos[v["id"]]}
        for v in versions
        if v["parent"] is not None and v["parent"] in pos
    ]
    return {
        "nodes": nodes,
        "edges": [
            {"x": [e["from"]["x"], e["to"]["x"]], "y": [e["from"]["y"], e["to"]["y"]]}
            for e in edges
        ],
    }


@router.get("/populations/{population_id}")
def population(request: Request, population_id: uuid.UUID, session: Session_ = None) -> Response:
    if not _signed_in(session):
        return _login()
    with api.session() as s:
        p = s.get(m.Population, population_id)
        if p is None:
            return _page(request, "missing.html", what=f"population {population_id}")
        experiment_id, name = p.experiment_id, p.name
    data = api.lineage(population_id)
    return _page(
        request,
        "population.html",
        name=name,
        experiment_id=experiment_id,
        data=data,
        graph=json.dumps(_layout(data["versions"])),
        colors=STATUS_COLORS,
    )


@router.get("/protocols/{version_id}")
def protocol(request: Request, version_id: uuid.UUID, session: Session_ = None) -> Response:
    if not _signed_in(session):
        return _login()
    with api.session() as s:
        v = s.get(m.ProtocolVersion, version_id)
        if v is None:
            return _page(request, "missing.html", what=f"protocol version {version_id}")
        population_id = v.population_id
    return _page(request, "protocol.html", p=api.protocol(version_id), population_id=population_id)


@router.get("/approvals")
def approvals(request: Request, session: Session_ = None, error: str | None = None) -> Response:
    if not _signed_in(session):
        return _login()
    return _page(request, "approvals.html", pending=api.approvals(), error=error)


@router.post("/approvals/{evaluation_id}")
def decide(
    request: Request,
    evaluation_id: uuid.UUID,
    decision: Annotated[str, Form()],
    note: Annotated[str, Form()] = "",
    session: Session_ = None,
) -> Response:
    if not _signed_in(session):
        return _login()
    from fastapi import HTTPException
    from pydantic import ValidationError

    try:
        api.decide(evaluation_id, api.DecisionIn(decision=decision, note=note))  # type: ignore[arg-type]
    except (HTTPException, ValidationError) as e:
        detail = e.detail if isinstance(e, HTTPException) else "unknown decision"
        return _page(request, "approvals.html", pending=api.approvals(), error=detail)
    return RedirectResponse("/ui/approvals", status_code=303)


@router.get("/episodes/{episode_id}")
def episode(request: Request, episode_id: uuid.UUID, session: Session_ = None) -> Response:
    if not _signed_in(session):
        return _login()
    with api.session() as s:
        e = s.get(m.Episode, episode_id)
        if e is None:
            return _page(request, "missing.html", what=f"episode {episode_id}")
        run_id = e.run_id
    try:
        trace = api.trace(episode_id)
    except Exception as exc:  # no stored trace, or not in the durable store
        return _page(request, "missing.html", what=f"the trace of episode {episode_id}: {exc}")
    return _page(request, "episode.html", t=trace, run_id=run_id)
