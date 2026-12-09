"""The agent tools against PostgreSQL (under the agent role) and the real sandbox."""

import base64
import json
import logging
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from ace.codecs import reference_codec
from ace.codecs.runner import CodecRunner
from ace.db import models as m
from ace.evaluator.promotion import activate
from ace.mcp.tools import AgentContext, AgentTools, Mode, ToolError
from ace.registry import Registry
from ace.sandbox import SandboxPool
from ace.sandbox.runtime import RuntimeMissing, runtime_path
from ace.store import FileStore

pytestmark = pytest.mark.integration
REFERENCE = Path(reference_codec.__file__).read_text()
REPRO = (
    '{"config_hash": "h", "models": {}, "seeds": {}, "hardware": {}, "protocol": {}, "task": {}}'
)
SECRET = "obj-hidden-answer-7"


@pytest.fixture(scope="module")
def pool() -> Iterator[SandboxPool]:
    try:
        runtime_path()
    except RuntimeMissing as e:
        if os.environ.get("ACE_REQUIRE_SANDBOX"):
            raise
        pytest.skip(str(e))
    p = SandboxPool(size=2)
    yield p
    p.close()


class CountingPool:
    def __init__(self, pool: SandboxPool) -> None:
        self.pool = pool
        self.calls = 0

    def run(self, *a: Any, **k: Any) -> Any:
        self.calls += 1
        return self.pool.run(*a, **k)


class World:
    def __init__(self, engine: Engine, store: FileStore, pool: SandboxPool) -> None:
        self.engine = engine
        self.store = store
        self.pool = CountingPool(pool)
        with Session(engine) as s, s.begin():
            exp = m.Experiment(id=uuid.uuid4(), name="tools", config={}, config_hash="h")
            s.add(exp)
            s.flush()
            self.population = uuid.uuid4()
            self.other_population = uuid.uuid4()
            for pid, name in ((self.population, "p"), (self.other_population, "q")):
                s.add(m.Population(id=pid, experiment_id=exp.id, name=name))
            s.flush()
            self.agents = {}
            for name, pid in (
                ("a", self.population),
                ("b", self.population),
                ("c", self.population),
                ("x", self.other_population),
            ):
                aid = uuid.uuid4()
                s.add(m.Agent(id=aid, population_id=pid, role="sender", model="mock"))
                self.agents[name] = aid
            s.flush()
            run, task, self.episode = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            s.execute(
                text(
                    "insert into runs (id, experiment_id, arm, seed, config_hash, "
                    "idempotency_key) values (:i, :e, 'C', 1, 'h', :k)"
                ),
                {"i": run, "e": exp.id, "k": uuid.uuid4().hex},
            )
            s.execute(
                text(
                    "insert into tasks (id, family, generator_version, seed, split, "
                    "sender_view, receiver_view) values (:i, 'referential', "
                    "'referential-2', 1, 'train', '{}', '{}')"
                ),
                {"i": task},
            )
            s.execute(
                text("insert into task_answers (task_id, answer) values (:t, :a)"),
                {"t": task, "a": json.dumps({"id": SECRET})},
            )
            s.execute(
                text("insert into episodes (id, run_id, task_id, repro) values (:i, :r, :t, :x)"),
                {"i": self.episode, "r": run, "t": task, "x": REPRO},
            )

    def tools(self, name: str, mode: Mode = "decoded") -> AgentTools:
        pop = self.other_population if name == "x" else self.population
        ctx = AgentContext(self.agents[name], pop, self.episode, mode)
        runner = CodecRunner(self.pool)  # type: ignore[arg-type]
        return AgentTools(ctx, sessionmaker(self.engine), self.store, runner, role="ace_agent")


@pytest.fixture
def world(migrated_engine: Engine, tmp_path: Path, pool: SandboxPool) -> World:
    return World(migrated_engine, FileStore(tmp_path / "artifacts"), pool)


def _code(fn: Any, *args: Any, **kw: Any) -> str:
    with pytest.raises(ToolError) as e:
        fn(*args, **kw)
    return e.value.code


def test_messages_reach_only_their_recipient_in_its_permitted_form(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    a = world.tools("a")
    v = a.propose_protocol(None, REFERENCE, {"payload": "object"}, "reference").version
    payload = {"target": "marker-zz9", "n": [1, 2, 3]}
    d1 = a.send_message(str(world.agents["b"]), v, payload)
    d2 = a.send_message(str(world.agents["c"]), v, payload)
    assert (d1.seq, d2.seq) == (1, 2)
    assert d1.wire_bytes == d1.framing_bytes + len(reference_codec.encode(payload))

    decoded = world.tools("b", "decoded").receive_messages()
    assert [msg.payload for msg in decoded.messages] == [payload]
    assert decoded.messages[0].symbols is None and decoded.cursor == 1
    assert world.tools("b").receive_messages(decoded.cursor).messages == []

    raw = world.tools("c", "raw").receive_messages()
    (msg,) = raw.messages
    assert msg.payload is None and msg.symbols is not None
    assert world.tools("c", "raw").decode(v, msg.symbols).payload == payload

    assert a.receive_messages().messages == []  # the sender's own messages are not its inbox
    leaked = decoded.model_dump_json() + raw.model_dump_json()
    for secret in ("created", "artifact", ".bin", str(world.episode)):
        assert secret not in leaked  # no timestamps, filenames or ids beyond the scope
    assert "marker-zz9" not in caplog.text  # nothing logged about message content


def test_messages_cannot_go_outside_the_population(world: World) -> None:
    a = world.tools("a")
    v = a.propose_protocol(None, REFERENCE, {}, "").version
    assert _code(a.send_message, str(world.agents["x"]), v, {"k": 1}) == "E_UNKNOWN_AGENT"
    assert _code(a.send_message, str(world.agents["a"]), v, {"k": 1}) == "E_UNKNOWN_AGENT"
    assert _code(world.tools("x").send_message, str(world.agents["a"]), v, {}) in (
        "E_UNKNOWN_AGENT",
        "E_UNKNOWN_VERSION",
    )


def test_codecs_run_only_in_the_sandbox_and_unsafe_ones_never_run(world: World) -> None:
    a = world.tools("a")
    v = a.propose_protocol(None, REFERENCE, {}, "").version
    before = world.pool.calls
    enc = a.encode(v, {"k": [True, None]})
    assert a.decode(v, enc.data).payload == {"k": [True, None]}
    assert world.pool.calls == before + 2
    bad = a.propose_protocol(None, "import os\nABI_VERSION = 1\n", {}, "")
    assert bad.status == "quarantined" and bad.problems
    calls = world.pool.calls
    assert _code(a.encode, bad.version, {}) == "E_UNUSABLE"
    assert _code(a.decode, bad.version, base64.b64encode(b"x").decode()) == "E_UNUSABLE"
    assert world.pool.calls == calls


def test_inspect_protocol_shows_the_protocol_and_nothing_of_the_evaluator(world: World) -> None:
    a = world.tools("a")
    root = a.propose_protocol(None, REFERENCE, {"s": 1}, "root").version
    child = a.propose_protocol(root, REFERENCE + "\n# v2\n", {"s": 2}, "smaller").version
    with Session(world.engine) as s:
        s.execute(text("SET LOCAL ROLE ace_evaluator"))
        vid = s.scalar(select(m.ProtocolVersion.id).where(m.ProtocolVersion.version_hash == child))
        assert vid is not None
        activate(s, world.population, vid, {"accuracy": 0.9, "answers": [SECRET]})
        s.commit()
    info = a.inspect_protocol(child)
    assert info.lineage == [child, root] and info.parent == root and info.active
    assert info.source.endswith("# v2\n") and info.rationale == "smaller"
    assert SECRET not in info.model_dump_json() and "accuracy" not in info.model_dump_json()
    assert _code(world.tools("x").inspect_protocol, child) == "E_UNKNOWN_VERSION"
    assert _code(a.inspect_protocol, "0" * 64) == "E_UNKNOWN_VERSION"


def test_propose_registers_an_immutable_candidate_and_never_activates(world: World) -> None:
    a = world.tools("a")
    p = a.propose_protocol(None, REFERENCE, {}, "first")
    again = a.propose_protocol(None, REFERENCE, {}, "first")
    assert p.status == "candidate" and p.created and not again.created
    with Session(world.engine) as s:
        assert Registry(s, world.store).active(world.population) is None
        assert s.scalar(select(m.Proposal.rationale)) == "first"
        status = s.scalar(select(m.ProtocolVersion.status))
    assert status == "candidate"


def test_test_protocol_runs_the_given_public_cases_and_reports_resources(world: World) -> None:
    a = world.tools("a")
    v = a.propose_protocol(None, REFERENCE, {}, "").version
    report = a.test_protocol(v, [{"x": 1}, {"y": "two", "z": [3.5]}])
    assert report.passed and len(report.cases) == 2
    assert report.fuel_used and report.fuel_used > 0 and report.seconds > 0
    assert [(c.raw_bytes, c.encoded_bytes) for c in report.cases] == [(7, 6), (21, 22)]
    lossy = a.propose_protocol(
        None,
        "ABI_VERSION = 1\ndef encode(p):\n    return b'x'\ndef decode(d):\n    return {}\n",
        {},
        "",
    ).version
    failed = a.test_protocol(lossy, [{"x": 1}])
    assert not failed.passed and failed.cases[0].error == "E_ROUNDTRIP"
    with Session(world.engine) as s:
        reg = Registry(s, world.store)
        kinds = {
            e.kind
            for e in reg.history(
                s.scalar(
                    select(m.ProtocolVersion.id).where(m.ProtocolVersion.version_hash == lossy)
                )  # type: ignore[arg-type]
            )
        }
    assert "failed" in kinds
    assert _code(a.test_protocol, v, [{"x": 1}] * 65) == "E_INPUT"


def test_negotiation_is_recorded_and_its_traffic_measured(world: World) -> None:
    a, b = world.tools("a"), world.tools("b")
    v = a.propose_protocol(None, REFERENCE, {}, "").version
    r = b.negotiate_protocol(v, str(world.agents["a"]), "accept", "fine by me")
    assert r.traffic_bytes > len("fine by me")
    with Session(world.engine) as s:
        row = s.execute(select(m.Negotiation.decision, m.Negotiation.traffic_bytes)).one()
    assert tuple(row) == ("accept", r.traffic_bytes)
    assert _code(a.negotiate_protocol, v, str(world.agents["a"]), "accept") == "E_UNKNOWN_AGENT"
    assert _code(b.negotiate_protocol, v, str(world.agents["c"]), "accept") == "E_NOT_PROPOSED"


def test_request_promotion_schedules_once_and_refuses_unsafe_candidates(world: World) -> None:
    a = world.tools("a")
    v = a.propose_protocol(None, REFERENCE, {}, "").version
    assert a.request_promotion(v).scheduled
    b = world.tools("b")
    b.negotiate_protocol(v, str(world.agents["a"]), "accept")  # later events keep it pending
    assert not a.request_promotion(v).scheduled
    bad = a.propose_protocol(None, "import os\nABI_VERSION = 1\n", {}, "").version
    assert _code(a.request_promotion, bad) == "E_UNUSABLE"
    with Session(world.engine) as s:
        n = s.scalar(
            text("select count(*) from protocol_events where kind = 'promotion_requested'")
        )
    assert n == 1


def test_feedback_is_only_released_aggregates_for_the_population(world: World) -> None:
    with Session(world.engine) as s:
        s.execute(text("SET LOCAL ROLE ace_evaluator"))
        for pid, agg in (
            (world.population, {"accuracy": 0.8}),
            (world.other_population, {"accuracy": 0.1}),
        ):
            s.add(m.ApprovedFeedback(population_id=pid, aggregates=agg))
        s.commit()
    items = world.tools("a").get_experiment_feedback().items
    assert [i.aggregates for i in items] == [{"accuracy": 0.8}]
    assert world.tools("a").get_experiment_feedback(items[-1].seq).items == []
    with Session(world.engine) as s:  # agents cannot release feedback to themselves
        s.execute(text("SET LOCAL ROLE ace_agent"))
        with pytest.raises(DBAPIError):
            s.execute(
                text("insert into approved_feedback (population_id, aggregates) values (:p, '{}')"),
                {"p": world.population},
            )
