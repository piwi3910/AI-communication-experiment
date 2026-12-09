"""The REST API over a recorded mock matched run, in a throwaway schema."""

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session

from ace import api, web
from ace.agents import FileMemoryStore
from ace.config import load_config
from ace.db import models as m
from ace.store import DbStore

from .conftest import URL

pytestmark = pytest.mark.integration
EXAMPLES = Path(__file__).parent.parent.parent / "examples"
H = {"Authorization": "Bearer adm"}


@pytest.fixture
def recorded(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, uuid.UUID, Engine]]:
    import asyncio

    from ace.evaluator.service import score_episode
    from ace.matched import entries_for, run_matched
    from ace.recording import Recorder

    config = load_config(EXAMPLES / "mock-baselines.yaml")
    store = DbStore(migrated_engine)
    done: list[Any] = []
    asyncio.run(
        run_matched(
            entries_for(config),
            store=store,
            memory=FileMemoryStore(tmp_path / "m"),
            limit=2,
            on_episode=lambda e, t, r: done.append((e, t, r)),
        )
    )
    with Session(migrated_engine) as s, s.begin():
        recorder = Recorder(s, config, store)
        for e, t, r in done:
            recorder.episode(r, split_task=t, config=e.config, label=e.label)
        experiment_id = recorder.experiment_id
    with migrated_engine.connect() as c:
        schema_name = c.execute(text("select current_schema()")).scalar_one()
    assert URL is not None
    evaluator = create_engine(
        URL, connect_args={"options": f"-c search_path={schema_name} -c role=ace_evaluator"}
    )
    with Session(evaluator) as s, s.begin():
        for eid in s.scalars(select(m.Episode.id)):
            score_episode(s, eid)
    monkeypatch.setenv("ACE_ADMIN_TOKEN", "adm")
    monkeypatch.setenv("ACE_AGENT_TOKEN", "agt")
    monkeypatch.setattr(api, "owner_engine", lambda: migrated_engine)
    monkeypatch.setattr(api, "evaluator_engine", lambda: evaluator)
    try:
        yield TestClient(web.app), experiment_id, migrated_engine
    finally:
        evaluator.dispose()


def test_comparison_export_and_report(recorded: tuple[TestClient, uuid.UUID, Engine]) -> None:
    client, eid, _ = recorded
    arms = client.get(f"/api/experiments/{eid}/comparison", headers=H).json()["arms"]
    labels = [a["label"] for a in arms]
    assert "A" in labels and "control" in labels
    assert all(a["scored"] == a["episodes"] for a in arms)
    jsonl = client.get(f"/api/experiments/{eid}/export.jsonl", headers=H).text.splitlines()
    csv = client.get(f"/api/experiments/{eid}/export.csv", headers=H).text.splitlines()
    assert len(jsonl) == len(csv) - 1 == sum(a["episodes"] for a in arms)
    assert '"repro"' in jsonl[0] and "bytes.wire" in csv[0]
    report = client.get(f"/api/experiments/{eid}/report.md", headers=H).text
    assert report.startswith("# Research report:") and "SYNTHETIC" in report.splitlines()[0]


def test_trace_shows_raw_and_decoded_and_replay_reproduces_it(
    recorded: tuple[TestClient, uuid.UUID, Engine],
) -> None:
    client, eid, engine = recorded
    with Session(engine) as s:
        episode = s.scalar(
            select(m.Episode)
            .join(m.Run, m.Run.id == m.Episode.run_id)
            .where(m.Run.experiment_id == eid, m.Run.arm == "A")
            .limit(1)
        )
        assert episode is not None
    trace = client.get(f"/api/episodes/{episode.id}/trace", headers=H).json()
    assert trace["messages"] and trace["messages"][0]["raw"]
    assert trace["decoded"] and "answer" not in trace["task"]
    replay = client.post(f"/api/episodes/{episode.id}/replay", headers=H).json()
    assert replay["faithful"] is True


def test_agent_views_never_return_evaluation_data(
    recorded: tuple[TestClient, uuid.UUID, Engine],
) -> None:
    client, eid, _ = recorded
    for path in (f"/api/experiments/{eid}/comparison", f"/api/experiments/{eid}/report.md"):
        assert client.get(path, headers={"Authorization": "Bearer agt"}).status_code == 403


def test_the_database_store_is_content_addressed_and_write_once(migrated_engine: Engine) -> None:
    from sqlalchemy.exc import DBAPIError

    from ace.store import ArtifactError, content_hash

    store = DbStore(migrated_engine)
    digest = store.put(b"frame")
    assert digest == content_hash(b"frame") and store.put(b"frame") == digest
    assert store.get(digest) == b"frame" and store.exists(digest)
    assert not store.exists("0" * 64)
    with pytest.raises(ArtifactError):
        store.get("0" * 64)
    with pytest.raises(DBAPIError), migrated_engine.begin() as c:
        c.execute(text("update artifact_blobs set content = 'x'"))
