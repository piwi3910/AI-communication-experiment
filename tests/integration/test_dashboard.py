"""Dashboard pages over launched, executed and scored runs, and the lineage view
(mock models, throwaway schema)."""

import functools
import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event, select, text
from sqlalchemy.orm import Session

from ace import api, jobs, web
from ace.codecs import reference_codec
from ace.db import models as m
from ace.launch import execute
from ace.registry import Registry
from ace.store import DbStore

from .conftest import URL

pytestmark = pytest.mark.integration
CONFIG = Path(__file__).parent.parent.parent / "examples" / "mock-baselines.yaml"
SCHEMA = {"payload": "object"}
SOURCE = Path(reference_codec.__file__).read_text()


def _scoped(schema: str, role: str) -> Engine:
    assert URL is not None
    return create_engine(URL, connect_args={"options": f"-c search_path={schema} -c role={role}"})


@pytest.fixture
def site(
    migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, Engine, Engine]]:
    with migrated_engine.connect() as c:
        schema = c.execute(text("select current_schema()")).scalar_one()
    evaluator, agent = _scoped(schema, "ace_evaluator"), _scoped(schema, "ace_agent")
    monkeypatch.setenv("ACE_ADMIN_TOKEN", "adm")
    monkeypatch.setenv("ACE_AGENT_TOKEN", "agt")
    monkeypatch.setattr(api, "owner_engine", lambda: migrated_engine)
    monkeypatch.setattr(api, "agent_engine", lambda: agent)
    client = TestClient(web.app, base_url="https://testserver")
    client.cookies.set("ace_session", "adm")
    try:
        yield client, evaluator, agent
    finally:
        evaluator.dispose()
        agent.dispose()


async def test_an_operator_creates_and_starts_a_run_from_the_dashboard(
    migrated_engine: Engine, site: tuple[TestClient, Engine, Engine]
) -> None:
    client, evaluator, _ = site
    r = client.post(
        "/ui/new",
        data={"config_text": CONFIG.read_text(), "labels": "control, A", "limit": "2"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    eid = uuid.UUID(r.headers["location"].rsplit("/", 1)[1])
    page = client.get(f"/ui/experiments/{eid}").text
    assert page.count('<span class="pill pending">pending</span>') == 4  # 2 labels x 2 seeds
    worker = jobs.Worker(migrated_engine, functools.partial(execute, evaluator=evaluator))
    while await worker.run_once() is not None:
        pass
    page = client.get(f"/ui/experiments/{eid}").text
    assert page.count('<span class="pill succeeded">succeeded</span>') == 4
    assert "synthetic: mock models" in page
    assert 'id="pareto-bytes"' in page and "data-charts=" in page
    assert re.search(r"<td>A</td>\s*<td>4</td>", page)  # 2 tasks x 2 seeds
    with Session(migrated_engine) as s:
        run = s.scalars(select(m.Run).where(m.Run.experiment_id == eid, m.Run.arm == "A")).first()
        assert run is not None
        episode = s.scalars(select(m.Episode.id).where(m.Episode.run_id == run.id)).first()
    run_page = client.get(f"/ui/runs/{run.id}").text
    assert "submitted" in run_page and "finished" in run_page
    trace = client.get(f"/ui/episodes/{episode}").text
    assert "Raw (as sent)" in trace and "Decoded (what the receiver saw)" in trace


def test_a_bad_config_is_shown_back_not_launched(site: tuple[TestClient, Engine, Engine]) -> None:
    client, _, _ = site
    r = client.post("/ui/new", data={"config_text": "name: x\nseeds: nope\n"})
    assert r.status_code == 200 and 'class="error"' in r.text


def _lineage(engine: Engine, evaluator: Engine) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    with Session(engine) as s, s.begin():
        e = m.Experiment(id=uuid.uuid4(), name="lin", config={}, config_hash="h")
        s.add(e)
        s.flush()
        p = m.Population(id=uuid.uuid4(), experiment_id=e.id, name="E/seed-1")
        s.add(p)
        s.flush()
        population_id = p.id
        reg = Registry(s, DbStore(engine))
        root = reg.propose(p.id, SOURCE, SCHEMA, rationale="root")
        bad = reg.propose(
            p.id,
            SOURCE + "# x\n",
            SCHEMA,
            parent_id=root.version_id,
            rationale="<script>alert(1)</script>",
        )
        quarantined = reg.propose(p.id, SOURCE + "# y\n", SCHEMA, parent_id=root.version_id)
        s.execute(
            text("update protocol_versions set status = 'rejected' where id = :i"),
            {"i": bad.version_id},
        )
        s.execute(
            text("update protocol_versions set status = 'quarantined' where id = :i"),
            {"i": quarantined.version_id},
        )
        ids = {
            "root": root.version_id,
            "rejected": bad.version_id,
            "quarantined": quarantined.version_id,
        }
    with Session(evaluator) as s, s.begin():  # only the evaluator may promote
        s.execute(
            text("update protocol_versions set status = 'active' where id = :i"),
            {"i": ids["root"]},
        )
    return population_id, ids


def test_the_lineage_graph_shows_each_status_and_escapes_agent_text(
    migrated_engine: Engine, site: tuple[TestClient, Engine, Engine]
) -> None:
    client, evaluator, _ = site
    population, ids = _lineage(migrated_engine, evaluator)
    page = client.get(f"/ui/populations/{population}").text
    for status in ("active", "rejected", "quarantined"):
        assert f'<span class="pill {status}">{status}</span>' in page
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    diff = client.get(f"/ui/protocols/{ids['rejected']}").text
    assert '<span class="add">+# x</span>' in diff


def test_agent_views_never_fetch_private_evaluation_data(
    migrated_engine: Engine, site: tuple[TestClient, Engine, Engine]
) -> None:
    client, _, agent = site
    with Session(migrated_engine) as s, s.begin():
        e = m.Experiment(id=uuid.uuid4(), name="ag", config={}, config_hash="h")
        s.add(e)
        s.flush()
        p = m.Population(id=uuid.uuid4(), experiment_id=e.id, name="E/seed-1")
        s.add(p)
        s.flush()
        v = Registry(s, DbStore(migrated_engine)).propose(p.id, SOURCE, SCHEMA, rationale="r")
        population_id = p.id
    statements: list[str] = []
    event.listen(agent, "before_cursor_execute", lambda *a: statements.append(a[2].lower()))
    r = client.get(
        f"/api/agent/protocols/{v.version_hash}",
        params={"population_id": str(population_id)},
        headers={"Authorization": "Bearer agt"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"version", "status", "schema", "rationale", "source"}
    assert statements, "the agent view must query through the agent role"
    for private in ("scores", "task_answers", "evaluations", "approved_feedback", "episodes"):
        assert not any(private in sql for sql in statements), private
    # and the role it uses could not read them anyway
    with Session(agent) as s, pytest.raises(Exception, match="permission denied"):
        s.execute(text("select * from task_answers"))


def _pending(
    engine: Engine, evaluator: Engine
) -> tuple[uuid.UUID, list[uuid.UUID], list[uuid.UUID]]:
    """A population with two candidates the evaluator holds for approval."""
    with Session(engine) as s, s.begin():
        e = m.Experiment(id=uuid.uuid4(), name="manual", config={}, config_hash="h")
        s.add(e)
        s.flush()
        p = m.Population(id=uuid.uuid4(), experiment_id=e.id, name="E/seed-1")
        s.add(p)
        s.flush()
        run_id = uuid.uuid4()
        s.execute(
            text(
                "insert into runs (id, experiment_id, arm, seed, config_hash, idempotency_key)"
                " values (:i, :e, 'E', 1, 'h', :k)"
            ),
            {"i": run_id, "e": e.id, "k": uuid.uuid4().hex},
        )
        reg = Registry(s, DbStore(engine))
        versions = [
            reg.propose(p.id, SOURCE + f"# {n}\n", SCHEMA, rationale=str(n)).version_id
            for n in range(2)
        ]
        population_id = p.id
    evaluations = []
    with Session(evaluator) as s, s.begin():
        for v in versions:
            ev = m.Evaluation(
                id=uuid.uuid4(),
                protocol_version_id=v,
                run_id=run_id,
                split="validation",
                accuracy=1.0,
                decision="pending",
                details={"reasons": ["held for manual approval"], "weighted_improvement": 0.4},
            )
            s.add(ev)
            evaluations.append(ev.id)
    return population_id, versions, evaluations


def test_an_operator_approves_or_declines_a_held_promotion(
    site: tuple[TestClient, Engine, Engine],
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, evaluator, _ = site
    monkeypatch.setattr(api, "evaluator_engine", lambda: evaluator)
    population, versions, evaluations = _pending(migrated_engine, evaluator)
    page = client.get("/ui/approvals")
    assert page.status_code == 200 and page.text.count("Approve</button>") == 2
    # agents cannot see or decide approvals
    agent = TestClient(web.app, base_url="https://testserver")
    headers = {"Authorization": "Bearer agt"}
    assert agent.get("/api/approvals", headers=headers).status_code == 403
    assert (
        agent.post(
            f"/api/evaluations/{evaluations[0]}/decision",
            headers=headers,
            json={"decision": "approve"},
        ).status_code
        == 403
    )
    r = client.post(
        f"/ui/approvals/{evaluations[0]}",
        data={"decision": "approve", "note": "looks right"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    r = client.post(f"/ui/approvals/{evaluations[1]}", data={"decision": "decline"})
    assert r.status_code == 200 and "Nothing is waiting for approval." in r.text
    with Session(migrated_engine) as s:
        assert Registry(s, DbStore(migrated_engine)).active(population) == versions[0]
        assert s.get_one(m.ProtocolVersion, versions[1]).status == "rejected"
        decisions = {
            ev.id: ev.decision
            for ev in s.scalars(select(m.Evaluation).where(m.Evaluation.id.in_(evaluations)))
        }
        assert decisions == {evaluations[0]: "promote", evaluations[1]: "reject"}
        op = s.scalars(
            select(m.OperatorDecision).where(m.OperatorDecision.evaluation_id == evaluations[0])
        ).one()
        assert op.decision == "approve" and op.note == "looks right"
    # deciding again is refused and shown back
    again = client.post(f"/ui/approvals/{evaluations[0]}", data={"decision": "decline"})
    assert "no pending evaluation" in again.text


H = {"Authorization": "Bearer adm"}


async def _executed(
    client: TestClient, engine: Engine, evaluator: Engine, labels: str = "A"
) -> uuid.UUID:
    r = client.post(
        "/ui/new",
        data={"config_text": CONFIG.read_text(), "labels": labels, "limit": "2"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    eid = uuid.UUID(r.headers["location"].rsplit("/", 1)[1])
    worker = jobs.Worker(engine, functools.partial(execute, evaluator=evaluator))
    while await worker.run_once() is not None:
        pass
    return eid


async def test_the_message_feed_shows_what_was_meant_and_what_crossed_the_wire(
    migrated_engine: Engine, site: tuple[TestClient, Engine, Engine]
) -> None:
    client, evaluator, _ = site
    eid = await _executed(client, migrated_engine, evaluator, "A, C:msgpack")
    msgs = client.get(f"/api/experiments/{eid}/messages", params={"limit": 200}).json()
    assert len(msgs) == 8  # 2 labels x 2 seeds x 2 tasks, one message each
    assert [x["at"] for x in msgs] == sorted((x["at"] for x in msgs), reverse=True)
    english = next(x for x in msgs if x["label"] == "A")
    assert english["codec"] == "text" and english["wire"] == english["meaning"]
    packed = next(x for x in msgs if x["label"] == "C:msgpack")
    assert packed["codec"] != "text" and packed["meaning"]
    assert bytes.fromhex(packed["wire"].replace(" ", ""))  # the frame, as hex
    assert client.get(f"/api/experiments/{eid}/messages", params={"limit": 3}).json() == msgs[:3]
    later = client.get(f"/api/experiments/{eid}/messages", params={"since": msgs[0]["at"]})
    assert later.json() == []
    page = client.get(f"/ui/experiments/{eid}/messages").text
    assert 'id="feed"' in page and f'data-experiment="{eid}"' in page
    assert f'href="/ui/experiments/{eid}/messages"' in client.get(f"/ui/experiments/{eid}").text
    # operator only: agents cannot read the feed
    no = TestClient(web.app, base_url="https://testserver")
    assert no.get(f"/api/experiments/{eid}/messages").status_code == 401
    as_agent = no.get(f"/api/experiments/{eid}/messages", headers={"Authorization": "Bearer agt"})
    assert as_agent.status_code == 403


def test_an_operator_pauses_resumes_and_cancels_a_whole_experiment(
    migrated_engine: Engine, site: tuple[TestClient, Engine, Engine]
) -> None:
    client, _, _ = site
    r = client.post(
        "/ui/new",
        data={"config_text": CONFIG.read_text(), "labels": "control, A", "limit": "2"},
        follow_redirects=False,
    )
    eid = uuid.UUID(r.headers["location"].rsplit("/", 1)[1])
    assert 'data-experiment="' in client.get(f"/ui/experiments/{eid}").text
    paused = client.post(f"/api/experiments/{eid}/control/pause", headers=H).json()
    assert paused == {"runs": 4, "statuses": {"pending": 4}}
    with Session(migrated_engine) as s:
        flags = s.scalars(select(m.Run.pause_requested).where(m.Run.experiment_id == eid))
        assert all(flags)
    assert client.post(f"/api/experiments/{eid}/control/resume", headers=H).json()["runs"] == 4
    assert client.post(f"/api/experiments/{eid}/control/resume", headers=H).json()["runs"] == 0
    assert client.post(f"/api/experiments/{eid}/control/retry", headers=H).json()["runs"] == 0
    cancelled = client.post(f"/api/experiments/{eid}/control/cancel", headers=H).json()
    assert cancelled == {"runs": 4, "statuses": {"cancelled": 4}}
    assert client.post(f"/api/experiments/{eid}/control/cancel", headers=H).json()["runs"] == 0
    assert client.post(f"/api/experiments/{eid}/control/stop", headers=H).status_code == 422
    missing = client.post(f"/api/experiments/{uuid.uuid4()}/control/pause", headers=H)
    assert missing.status_code == 404


async def test_an_operator_queues_variants_from_the_experiment_page(
    migrated_engine: Engine, site: tuple[TestClient, Engine, Engine]
) -> None:
    client, evaluator, _ = site
    eid = await _executed(client, migrated_engine, evaluator)
    nothing = client.post(f"/ui/experiments/{eid}/variants", data={}, follow_redirects=False)
    assert nothing.status_code == 303 and "error=" in nothing.headers["location"]
    bad = client.post(
        f"/ui/experiments/{eid}/variants",
        data={"transfer": "qwen"},
        follow_redirects=False,
    )
    assert "error=" in bad.headers["location"]
    shown = client.get(bad.headers["location"]).text
    assert 'class="error"' in shown and "sender&gt;receiver" in shown
    r = client.post(
        f"/ui/experiments/{eid}/variants",
        data={"final_test": "true", "limit": "1", "corrupt": "0.05"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].endswith("?queued=4"), r.headers
    assert "Queued 4 variant runs." in client.get(r.headers["location"]).text
    labels = {x["label"] for x in client.get(f"/api/experiments/{eid}/progress").json()}
    assert {"A@test", "A@corrupt-0.05"} <= labels, labels
