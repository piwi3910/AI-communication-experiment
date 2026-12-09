"""The protocol registry against PostgreSQL: immutability, lineage, quarantine,
atomic activation, rollback, and that only the evaluator activates."""

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ace.codecs import reference_codec
from ace.db import models as m
from ace.evaluator.promotion import PromotionRefused, activate, last_known_good, rollback
from ace.registry import Registry
from ace.store import FileStore

pytestmark = pytest.mark.integration
REFERENCE = Path(reference_codec.__file__).read_text()
SCHEMA = {"payload": "object"}


def variant(n: int) -> str:
    return REFERENCE + f"\n# variant {n}\n"


@pytest.fixture
def population(migrated_engine: Engine) -> uuid.UUID:
    with Session(migrated_engine) as s, s.begin():
        e = m.Experiment(id=uuid.uuid4(), name="reg", config={}, config_hash="h")
        s.add(e)
        s.flush()
        p = m.Population(id=uuid.uuid4(), experiment_id=e.id, name="p")
        s.add(p)
        return p.id


@pytest.fixture
def registry(migrated_engine: Engine, tmp_path: Path) -> Iterator[Registry]:
    with Session(migrated_engine) as s, s.begin():
        yield Registry(s, FileStore(tmp_path / "artifacts"))


def _as(engine: Engine, role: str) -> Session:
    s = Session(engine)
    s.execute(text(f"SET ROLE {role}"))
    return s


def _refused(session: Session, sql: str, params: dict[str, object]) -> str:
    try:
        with session.begin_nested():
            session.execute(text(sql), params)
    except DBAPIError as e:
        return str(e.orig)
    return ""


def test_a_stored_version_cannot_change_and_edits_make_children(
    migrated_engine: Engine, population: uuid.UUID, tmp_path: Path
) -> None:
    store = FileStore(tmp_path / "a")
    with Session(migrated_engine) as s, s.begin():
        reg = Registry(s, store)
        root = reg.propose(population, variant(0), SCHEMA, rationale="start")
        child = reg.propose(population, variant(1), SCHEMA, parent_id=root.version_id)
        again = reg.propose(population, variant(1), SCHEMA, parent_id=root.version_id)
    assert root.created and child.created and not again.created
    assert again.version_id == child.version_id
    with Session(migrated_engine) as s:  # even the schema owner cannot rewrite it
        for column, value in (
            ("source_artifact_hash", "0" * 64),
            ("schema", '{"x": 1}'),
            ("parent_id", None),
            ("rationale", "rewritten"),
        ):
            msg = _refused(
                s,
                f"update protocol_versions set {column} = :v where id = :id",
                {"v": value, "id": child.version_id},
            )
            assert "immutable" in msg, column
        assert "never deleted" in _refused(
            s, "delete from protocol_versions where id = :id", {"id": child.version_id}
        )


def test_lineage_walks_to_the_root(
    migrated_engine: Engine, population: uuid.UUID, tmp_path: Path
) -> None:
    with Session(migrated_engine) as s, s.begin():
        reg = Registry(s, FileStore(tmp_path / "a"))
        ids = [reg.propose(population, variant(0), SCHEMA).version_id]
        for n in range(1, 6):
            ids.append(reg.propose(population, variant(n), SCHEMA, parent_id=ids[-1]).version_id)
        assert reg.lineage(ids[-1]) == list(reversed(ids))
        assert reg.lineage(ids[0]) == [ids[0]]


def test_invalid_source_is_quarantined_with_its_reasons_and_kept(
    migrated_engine: Engine, population: uuid.UUID, tmp_path: Path
) -> None:
    with Session(migrated_engine) as s, s.begin():
        reg = Registry(s, FileStore(tmp_path / "a"))
        bad = reg.propose(population, "import os\nABI_VERSION = 1\n", SCHEMA)
        assert bad.status == "quarantined" and bad.problems
        kinds = [e.kind for e in reg.history(bad.version_id)]
        assert kinds == ["proposed", "quarantined"]
        reasons = reg.history(bad.version_id)[1].details["problems"]
        assert any("os" in r["message"] for r in reasons)
        reg.log_failure(bad.version_id, "sandbox", "E_FUEL", "fuel budget exhausted")
        assert reg.history(bad.version_id)[-1].details["code"] == "E_FUEL"
        with pytest.raises(PromotionRefused):
            activate(s, population, bad.version_id, {})
    with Session(migrated_engine) as s:
        assert s.get(m.ProtocolVersion, bad.version_id) is not None  # kept, not deleted


def test_proposals_never_activate_and_agents_cannot_activate(
    migrated_engine: Engine, population: uuid.UUID, tmp_path: Path
) -> None:
    with Session(migrated_engine) as s, s.begin():
        v = Registry(s, FileStore(tmp_path / "a")).propose(population, variant(0), SCHEMA)
    assert v.status == "candidate"
    agent = _as(migrated_engine, "ace_agent")
    try:
        assert _refused(
            agent,
            "update protocol_versions set status = 'active' where id = :id",
            {"id": v.version_id},
        )
        assert _refused(
            agent,
            "insert into active_protocols (population_id, protocol_version_id) values (:p, :v)",
            {"p": population, "v": v.version_id},
        )
        assert "never created active" in _refused(
            agent,
            "insert into protocol_versions (population_id, version_hash, source_artifact_hash, "
            "schema, status) select population_id, :h, source_artifact_hash, schema, 'active' "
            "from protocol_versions where id = :id",
            {"h": "f" * 64, "id": v.version_id},
        )
    finally:
        agent.close()


def test_only_the_evaluator_role_activates(
    migrated_engine: Engine, population: uuid.UUID, tmp_path: Path
) -> None:
    with Session(migrated_engine) as s, s.begin():
        v = Registry(s, FileStore(tmp_path / "a")).propose(population, variant(0), SCHEMA)
        s.execute(
            text(
                "grant usage on schema "
                + s.scalar(text("select quote_ident(current_schema())"))
                + " to ace_test_controller"
            )
        )
        s.execute(
            text(
                "grant all on protocol_versions, active_protocols, protocol_events, populations "
                "to ace_test_controller"
            )
        )
    controller = _as(migrated_engine, "ace_test_controller")
    try:
        with pytest.raises(DBAPIError, match="only the evaluator"):
            activate(controller, population, v.version_id, {})
    finally:
        controller.rollback()
        controller.close()
    evaluator = _as(migrated_engine, "ace_evaluator")
    try:
        assert activate(evaluator, population, v.version_id, {"accuracy": 1.0}) is None
        evaluator.commit()
    finally:
        evaluator.close()
    with Session(migrated_engine) as s:
        assert Registry(s, FileStore(tmp_path / "a")).active(population) == v.version_id


def test_activation_is_atomic_for_readers(
    migrated_engine: Engine, population: uuid.UUID, tmp_path: Path
) -> None:
    store = FileStore(tmp_path / "a")
    with Session(migrated_engine) as s, s.begin():
        reg = Registry(s, store)
        a = reg.propose(population, variant(0), SCHEMA).version_id
        b = reg.propose(population, variant(1), SCHEMA, parent_id=a).version_id
        activate(s, population, a, {})
    writer = _as(migrated_engine, "ace_evaluator")
    reader = Session(migrated_engine)
    try:
        activate(writer, population, b, {})  # not yet committed
        seen = reader.execute(
            text(
                "select ap.protocol_version_id, pv.status from active_protocols ap "
                "join protocol_versions pv on pv.id = ap.protocol_version_id "
                "where ap.population_id = :p"
            ),
            {"p": population},
        ).one()
        assert tuple(seen) == (a, "active")  # the old version, whole
        reader.rollback()
        writer.commit()
        seen = reader.execute(
            text(
                "select ap.protocol_version_id, pv.status from active_protocols ap "
                "join protocol_versions pv on pv.id = ap.protocol_version_id "
                "where ap.population_id = :p"
            ),
            {"p": population},
        ).one()
        assert tuple(seen) == (b, "active")  # the new version, whole
        statuses = dict(
            reader.execute(text("select id, status from protocol_versions")).tuples().all()
        )
        assert statuses == {a: "retired", b: "active"}
    finally:
        writer.close()
        reader.close()


def test_rollback_restores_the_last_known_good_version_and_records_it(
    migrated_engine: Engine, population: uuid.UUID, tmp_path: Path
) -> None:
    evaluator = _as(migrated_engine, "ace_evaluator")
    with Session(migrated_engine) as s, s.begin():
        reg = Registry(s, FileStore(tmp_path / "a"))
        a = reg.propose(population, variant(0), SCHEMA).version_id
        b = reg.propose(population, variant(1), SCHEMA, parent_id=a).version_id
        c = reg.propose(population, variant(2), SCHEMA, parent_id=b).version_id
    try:
        activate(evaluator, population, a, {})
        activate(evaluator, population, b, {})
        assert rollback(evaluator, population, "regression on validation") == a
        activate(evaluator, population, c, {})
        assert last_known_good(evaluator, population) == a  # b was rolled back
        assert rollback(evaluator, population, "regression again") == a
        evaluator.commit()
    finally:
        evaluator.close()
    with Session(migrated_engine) as s:
        reg = Registry(s, FileStore(tmp_path / "a"))
        assert reg.active(population) == a
        assert [e.kind for e in reg.history(b)] == ["proposed", "activated", "rolled_back"]
        assert reg.history(b)[-1].details["reason"] == "regression on validation"
        assert s.get(m.ProtocolVersion, b).status == "rejected"  # type: ignore[union-attr]
        assert "append-only" in _refused(s, "delete from protocol_events", {})
        with pytest.raises(PromotionRefused):
            rollback(s, uuid.uuid4(), "no such population")
