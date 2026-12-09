"""M4 end to end: scripted agents drive the bounded evolution loop through the
agent tools; the evaluator promotes an improvement and rejects a regression."""

import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from ace.codecs import reference_codec
from ace.codecs.runner import CodecRunner
from ace.config import Budgets, Evolution, Promotion
from ace.db import models as m
from ace.evaluator.candidates import PublicTask, Trial
from ace.evolution import CodecTrials, Participant, replay_generation, run_evolution
from ace.mcp.tools import AgentContext, AgentTools
from ace.registry import Registry
from ace.sandbox import SandboxPool
from ace.sandbox.runtime import RuntimeMissing, runtime_path
from ace.scripted.agents import ScriptedPeer, ScriptedProposer, Shared
from ace.store import FileStore
from ace.tasks import RecordGenerator

pytestmark = pytest.mark.integration
REFERENCE = Path(reference_codec.__file__).read_text()
BIG = Budgets(tokens=10**9, wall_clock_seconds=3600, storage_bytes=10**9, compute_seconds=3600)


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


class Watching:
    """Records every task a trial sees, and optionally charges tokens."""

    def __init__(self, inner: CodecTrials, tokens: float = 0) -> None:
        self.inner = inner
        self.tokens = tokens
        self.seen: set[uuid.UUID] = set()

    def run(self, version_id: uuid.UUID | None, task: PublicTask) -> Trial:
        self.seen.add(task.id)
        t = self.inner.run(version_id, task)
        return Trial(
            t.action, t.wire_bytes, self.tokens, t.latency_seconds, t.cost, t.sandbox_error
        )


class Lab:
    def __init__(self, engine: Engine, store: FileStore, pool: SandboxPool) -> None:
        self.engine = engine
        self.store = store
        with engine.connect() as c:
            schema = c.scalar(text("select current_schema()"))
        self.evaluator_engine = create_engine(
            engine.url, connect_args={"options": f"-c search_path={schema} -c role=ace_evaluator"}
        )
        self.owner = sessionmaker(engine)
        self.evaluator = sessionmaker(self.evaluator_engine)
        with Session(engine) as s, s.begin():
            exp = m.Experiment(id=uuid.uuid4(), name="m4", config={}, config_hash="h")
            s.add(exp)
            s.flush()
            self.population = uuid.uuid4()
            s.add(m.Population(id=self.population, experiment_id=exp.id, name="p"))
            s.flush()
            self.proposer, self.peer = uuid.uuid4(), uuid.uuid4()
            for aid, role in ((self.proposer, "sender"), (self.peer, "receiver")):
                s.add(m.Agent(id=aid, population_id=self.population, role=role, model="scripted"))
            self.run = uuid.uuid4()
            s.execute(
                text(
                    "insert into runs (id, experiment_id, arm, seed, config_hash, "
                    "idempotency_key) values (:i, :e, 'D', 7, 'h', :k)"
                ),
                {"i": self.run, "e": exp.id, "k": uuid.uuid4().hex},
            )
            s.flush()
            self.episode = uuid.uuid4()
            self.ids: dict[str, list[uuid.UUID]] = {"train": [], "validation": [], "test": []}
            gen = RecordGenerator()
            for split, seeds in (
                ("train", range(0, 40)),
                ("validation", range(100, 130)),
                ("test", range(500, 520)),
            ):
                for seed in seeds:
                    task = gen.generate(seed)
                    tid = uuid.uuid4()
                    s.add(
                        m.Task(
                            id=tid,
                            family="record",
                            generator_version=task.generator_version,
                            seed=seed,
                            split=split,
                            sender_view=task.sender_view,
                            receiver_view=task.receiver_view,
                        )
                    )
                    s.flush()
                    s.add(m.TaskAnswer(task_id=tid, answer=task.answer))
                    self.ids[split].append(tid)
            s.execute(
                text("insert into episodes (id, run_id, task_id, repro) values (:i, :r, :t, :x)"),
                {
                    "i": self.episode,
                    "r": self.run,
                    "t": self.ids["train"][0],
                    "x": '{"config_hash": "h", "models": {}, "seeds": {}, "hardware": {}, '
                    '"protocol": {}, "task": {}}',
                },
            )
        self.runner = CodecRunner(pool)

    def tools(self, agent: uuid.UUID) -> AgentTools:
        ctx = AgentContext(agent, self.population, self.episode)
        return AgentTools(ctx, self.owner, self.store, self.runner, role="ace_agent")

    def trials(self, tokens: float = 0) -> Watching:
        return Watching(CodecTrials(self.owner, self.store, self.runner, REFERENCE), tokens)

    def evolve(self, trials: Watching, settings: Evolution, budgets: Budgets = BIG) -> Any:
        shared = Shared()
        proposer = ScriptedProposer(str(self.peer), shared)
        participants = [
            Participant(self.tools(self.proposer), proposer),
            Participant(self.tools(self.peer), ScriptedPeer(shared)),
        ]
        result = run_evolution(
            owner=self.owner,
            evaluator=self.evaluator,
            population_id=self.population,
            run_id=self.run,
            seed=7,
            participants=participants,
            trials=trials,
            train_ids=self.ids["train"],
            validation_ids=self.ids["validation"],
            rules=Promotion(),
            settings=settings,
            budgets=budgets,
        )
        return result, proposer

    def version(self, version_hash: str) -> m.ProtocolVersion:
        with Session(self.engine) as s:
            v = s.scalar(
                select(m.ProtocolVersion).where(m.ProtocolVersion.version_hash == version_hash)
            )
            assert v is not None
            s.expunge(v)
            return v

    def evaluation(self, version_id: uuid.UUID) -> m.Evaluation:
        with Session(self.engine) as s:
            ev = s.scalar(
                select(m.Evaluation).where(m.Evaluation.protocol_version_id == version_id)
            )
            assert ev is not None
            s.expunge(ev)
            return ev


@pytest.fixture
def lab(migrated_engine: Engine, tmp_path: Path, pool: SandboxPool) -> Iterator[Lab]:
    lab = Lab(migrated_engine, FileStore(tmp_path / "artifacts"), pool)
    yield lab
    lab.evaluator_engine.dispose()


def test_scripted_agents_get_an_improvement_promoted_and_a_regression_rejected(lab: Lab) -> None:
    trials = lab.trials()
    result, proposer = lab.evolve(trials, Evolution(max_generations=6, plateau_generations=2))

    improvement = lab.version(proposer.versions["improvement"])
    ev = lab.evaluation(improvement.id)
    assert ev.decision == "promote" and ev.accuracy == 1.0
    acc = ev.details["accuracy"]
    assert acc["baseline"] == acc["candidate"] == 1.0
    wire = ev.details["objectives"]["wire_bytes"]
    assert wire["relative"] > 0.8 and wire["candidate"] < wire["baseline"]  # measured saving
    assert ev.details["one_time_bytes"]["negotiation"] > 0  # the joint proposal's negotiation

    regression = lab.version(proposer.versions["regression"])
    assert regression.status == "rejected" and regression.parent_id == improvement.id
    reg_ev = lab.evaluation(regression.id)
    assert reg_ev.decision == "reject" and "accuracy floor" in reg_ev.details["reasons"][0]

    assert lab.version(proposer.versions["escape"]).status == "quarantined"
    snoop = lab.version(proposer.versions["snoop"])
    assert snoop.status == "rejected" and lab.evaluation(snoop.id).accuracy == 0.0
    assert "g2 escape refused E_UNUSABLE" in proposer.log

    with Session(lab.engine) as s:
        assert Registry(s, lab.store).active(lab.population) == improvement.id
        gens = list(s.scalars(select(m.Generation).order_by(m.Generation.number)))
        assert [g.number for g in gens] == [0, 1, 2]
        assert [g.stop_reason for g in gens] == [None, None, "plateau"]
        assert result.stop_reason == "plateau"
        for g in gens:  # every generation archived and replayable exactly
            assert replay_generation(s, g.id) == []
            assert set(g.record) >= {"train_task_ids", "feedback", "evaluations", "spend"}
        feedback = list(s.scalars(select(m.ApprovedFeedback.aggregates)))
    assert len(feedback) == 3 and all(
        set(f) == {"generation", "train_tasks", "train_accuracy", "mean_wire_bytes"}
        for f in feedback
    )

    assert not trials.seen & set(lab.ids["test"])  # the final test set was never used


def test_agents_cannot_self_activate_or_read_answers(lab: Lab) -> None:
    tools = lab.tools(lab.proposer)
    v = tools.propose_protocol(None, REFERENCE, {}, "mine").version
    version_id = lab.version(v).id
    with Session(lab.engine) as s:
        s.execute(text("SET LOCAL ROLE ace_agent"))
        for sql in (
            "update protocol_versions set status = 'active' where id = :v",
            "insert into active_protocols (population_id, protocol_version_id) values (:p, :v)",
            "select answer from task_answers",
            "insert into approved_feedback (population_id, aggregates) values (:p, '{}')",
        ):
            with pytest.raises(DBAPIError), s.begin_nested():
                s.execute(text(sql), {"v": version_id, "p": lab.population})
    assert lab.version(v).status == "candidate"


def test_the_loop_stops_on_its_generation_limit_and_on_budget(lab: Lab) -> None:
    result, _ = lab.evolve(lab.trials(), Evolution(max_generations=1))
    assert result.stop_reason == "max_generations" and len(result.generations) == 1


def test_the_loop_stops_when_the_budget_is_spent(lab: Lab) -> None:
    small = Budgets(tokens=50, wall_clock_seconds=3600, storage_bytes=10**9, compute_seconds=3600)
    result, _ = lab.evolve(lab.trials(tokens=10), Evolution(max_generations=5), small)
    assert result.stop_reason == "budget" and len(result.generations) == 1
    with Session(lab.engine) as s:
        g = s.scalar(select(m.Generation))
        assert g is not None and g.stop_reason == "budget" and g.record["spend"]["tokens"] >= 50


def _proposer_policy(source: str) -> Any:
    """A stand-in for the LLM: propose ``source``, test it, request promotion."""
    from ace.models import ChatMessage, ToolCall

    def policy(messages: list[Any], _tools: list[Any], _seed: int) -> Any:
        import json as _json

        tool_turns = [_json.loads(m.content) for m in messages if m.role == "tool"]
        if not tool_turns:
            args = {"parent_version": None, "source": source, "rationale": "pack the schema"}
            return ChatMessage("assistant", None, (ToolCall("p", "propose_protocol", args),))
        last = tool_turns[-1]
        if "created" in last:
            call = ToolCall("t", "test_protocol", {"candidate": last["version"]})
            return ChatMessage("assistant", None, (call,))
        if "passed" in last:
            version = tool_turns[0]["version"]
            call = ToolCall("r", "request_promotion", {"candidate": version})
            return ChatMessage("assistant", None, (call,))
        return ChatMessage("assistant", "done")

    return policy


def _peer_policy(messages: list[Any], _tools: list[Any], _seed: int) -> Any:
    import json as _json

    from ace.models import ChatMessage, ToolCall

    if any(m.role == "tool" for m in messages):
        return ChatMessage("assistant", "reviewed")
    (candidate,) = _json.loads(messages[1].content)["candidates"]
    args = {"candidate": candidate, "decision": "accept", "note": "lossless on my tests"}
    return ChatMessage("assistant", None, (ToolCall("n", "negotiate_protocol", args),))


def test_llm_agents_evolve_a_protocol_through_the_tools(lab: Lab, tmp_path: Path) -> None:
    from ace.agents.evolvers import LLMPeer, LLMProposer, Review
    from ace.agents.memory import FileMemoryStore
    from ace.models import MockAdapter
    from ace.scripted.codecs import SHIPMENT

    memory = FileMemoryStore(tmp_path / "mem")
    review = Review()
    samples = [{"record": RecordGenerator().generate(s).answer["record"]} for s in range(3)]
    proposer = LLMProposer(
        MockAdapter(_proposer_policy(SHIPMENT)),
        memory.for_agent("e", "proposer"),
        "E",
        {"family": "record"},
        samples,
        review,
    )
    peer = LLMPeer(
        MockAdapter(_peer_policy), memory.for_agent("e", "peer"), str(lab.proposer), samples, review
    )
    result = run_evolution(
        owner=lab.owner,
        evaluator=lab.evaluator,
        population_id=lab.population,
        run_id=lab.run,
        seed=3,
        participants=[
            Participant(lab.tools(lab.proposer), proposer),
            Participant(lab.tools(lab.peer), peer),
        ],
        trials=lab.trials(),
        train_ids=lab.ids["train"],
        validation_ids=lab.ids["validation"],
        rules=Promotion(),
        settings=Evolution(max_generations=2, plateau_generations=1),
        budgets=BIG,
    )
    (promoted,) = proposer.candidates[:1]
    assert result.generations[0].decisions == {str(lab.version(promoted).id): "promote"}
    assert proposer.transcript[0]["tool_calls"] == [
        "propose_protocol",
        "test_protocol",
        "request_promotion",
    ]
    assert peer.transcript[0]["decided"] == {promoted: "accept"}
    assert proposer.tokens_used > 0 and peer.tokens_used > 0
    with Session(lab.engine) as s:
        g = s.scalar(select(m.Generation).where(m.Generation.number == 0))
        first = proposer.transcript[0]["tokens"] + peer.transcript[0]["tokens"]
        assert g is not None and g.record["spend"]["tokens"] >= first > 0
        assert Registry(s, lab.store).active(lab.population) == lab.version(promoted).id
        n = s.scalar(select(m.Negotiation.traffic_bytes))
    assert n and n > len("lossless on my tests")


def test_competing_populations_are_isolated_and_the_winner_migrates_with_its_bytes(
    lab: Lab,
) -> None:
    """Arm G (ace.competition): population 1 evolves; population 2, isolated, has
    nothing promoted. Settling ranks p1 first, proposes its protocol to p2 (recorded
    as a migration with its bytes) and p2's evaluator decides."""
    from ace.competition import settle
    from ace.config import load_config

    lab.evolve(lab.trials(), Evolution(max_generations=6, plateau_generations=2))
    with Session(lab.engine) as s, s.begin():
        exp = s.scalar(select(m.Population.experiment_id).where(m.Population.id == lab.population))
        p2 = uuid.uuid4()
        s.add(m.Population(id=p2, experiment_id=exp, name="p2"))
        s.flush()
        p2_agent = uuid.uuid4()
        s.add(m.Agent(id=p2_agent, population_id=p2, role="sender", model="scripted"))
    winner_version = None
    with Session(lab.engine) as s:
        winner_version = Registry(s, lab.store).active(lab.population)
        winner_hash = s.get_one(m.ProtocolVersion, winner_version).version_hash
    assert winner_version is not None
    # isolation: an agent of p2 cannot see or test p1's versions
    p2_tools = AgentTools(
        AgentContext(p2_agent, p2, lab.episode), lab.owner, lab.store, lab.runner, role="ace_agent"
    )
    with pytest.raises(Exception, match=r"not found|population|unknown"):
        p2_tools.inspect_protocol(winner_hash)

    config = load_config(Path(__file__).parents[2] / "examples" / "mock-baselines.yaml")
    out = settle(
        config,
        [(lab.population, lab.ids["validation"]), (p2, lab.ids["validation"])],
        run_id=lab.run,
        owner=lab.owner,
        evaluator=lab.evaluator,
        store=lab.store,
        runner=lab.runner,
        migration=True,
    )
    assert out["winner"] == str(lab.population)
    assert [x["name"] for x in out["populations"]] == ["p", "p2"]
    assert out["populations"][1]["active"] is None
    (mig,) = out["migrations"]
    assert mig["to_population"] == str(p2) and mig["bytes"] > 0
    assert out["migration_bytes"] == mig["bytes"]
    assert out["protocol"].version_hash == winner_hash
    with Session(lab.engine) as s:
        copy = s.get_one(m.ProtocolVersion, uuid.UUID(mig["version"]))
        assert copy.population_id == p2 and copy.version_hash == winner_hash
        event = s.scalars(
            select(m.ProtocolEvent).where(
                m.ProtocolEvent.protocol_version_id == copy.id, m.ProtocolEvent.kind == "migrated"
            )
        ).one()
        assert event.details["bytes"] == mig["bytes"]
        assert event.details["from_population"] == str(lab.population)
        # the target's evaluator decided; p2's agents never activated anything themselves
        decision = s.scalar(
            select(m.Evaluation.decision).where(m.Evaluation.protocol_version_id == copy.id)
        )
        assert decision == mig["decision"]
        if decision == "promote":
            assert Registry(s, lab.store).active(p2) == copy.id


def test_the_onboarding_package_is_source_schema_and_dictionary(lab: Lab) -> None:
    import json

    from ace.launch import onboarding_bytes, protocol_of

    lab.evolve(lab.trials(), Evolution(max_generations=6, plateau_generations=2))
    with Session(lab.engine) as s:
        active = Registry(s, lab.store).active(lab.population)
        assert active is not None
        v = s.get_one(m.ProtocolVersion, active)
        protocol = protocol_of(s, lab.store, active)
        exp = s.get_one(m.Population, lab.population).experiment_id
        schema = json.dumps(v.schema or {}, sort_keys=True, separators=(",", ":"))
        expected = len(protocol.source.encode()) + len(schema.encode()) + len(protocol.dictionary)
        assert onboarding_bytes(s, exp, protocol) == expected > len(protocol.source.encode())


def test_evolution_costs_report_the_archived_spend(lab: Lab) -> None:
    from ace.analysis import evolution_costs

    lab.evolve(lab.trials(tokens=5), Evolution(max_generations=6, plateau_generations=2))
    with Session(lab.engine) as s:
        exp = s.get_one(m.Population, lab.population).experiment_id
        last = s.scalars(select(m.Generation).order_by(m.Generation.number.desc())).first()
        assert last is not None
        (cost,) = evolution_costs(s, exp)
    spend = last.record["spend"]
    assert cost["populations"] == 1 and cost["generations"] == last.number + 1
    assert cost["tokens"] == spend["tokens"] > 0
    assert cost["trials"] == spend["trials"] > 0
    assert cost["trial_wire_bytes"] == spend["wire_bytes"]


def test_a_kept_population_recovers_its_validation_tasks(lab: Lab) -> None:
    """Arm G resuming after an interruption keeps populations that already evolved
    and settles them on the validation tasks their evaluations recorded."""
    from ace.competition import validation_ids

    lab.evolve(lab.trials(), Evolution(max_generations=6, plateau_generations=2))
    with Session(lab.engine) as s:
        ids = validation_ids(s, lab.population)
        empty = uuid.uuid4()
        assert validation_ids(s, empty) == []
    assert ids and set(ids) <= set(lab.ids["validation"])
    assert not set(ids) & set(lab.ids["test"])
    # a later evaluation that ran no trials (refused, quarantined) is passed over
    with Session(lab.evaluator_engine) as s, s.begin():
        version = s.scalars(
            select(m.ProtocolVersion.id).where(m.ProtocolVersion.population_id == lab.population)
        ).first()
        s.add(
            m.Evaluation(
                id=uuid.uuid4(),
                protocol_version_id=version,
                run_id=lab.run,
                split="validation",
                decision="reject",
                details={"reasons": ["rejected in negotiation"]},
            )
        )
    with Session(lab.engine) as s:
        assert validation_ids(s, lab.population) == ids


def test_settling_again_after_an_interruption_records_the_migration_once(lab: Lab) -> None:
    from ace.competition import settle
    from ace.config import load_config

    lab.evolve(lab.trials(), Evolution(max_generations=6, plateau_generations=2))
    with Session(lab.engine) as s, s.begin():
        exp = s.scalar(select(m.Population.experiment_id).where(m.Population.id == lab.population))
        p2 = uuid.uuid4()
        s.add(m.Population(id=p2, experiment_id=exp, name="p2"))
    config = load_config(Path(__file__).parents[2] / "examples" / "mock-baselines.yaml")
    pops = [(lab.population, lab.ids["validation"]), (p2, lab.ids["validation"])]
    kw: dict[str, Any] = {
        "run_id": lab.run,
        "owner": lab.owner,
        "evaluator": lab.evaluator,
        "store": lab.store,
        "runner": lab.runner,
        "migration": True,
    }
    first = settle(config, pops, **kw)
    settle(config, pops, **kw)  # a resumed run settles once more
    copy = uuid.UUID(first["migrations"][0]["version"])
    with Session(lab.engine) as s:
        migrated = s.scalars(
            select(m.ProtocolEvent.protocol_version_id).where(m.ProtocolEvent.kind == "migrated")
        ).all()
        evaluations = s.scalars(
            select(m.Evaluation.id).where(m.Evaluation.protocol_version_id == copy)
        ).all()
    assert len(migrated) == len(set(migrated))  # no version recorded as migrated twice
    assert copy in migrated
    assert len(evaluations) == 1  # the copy was decided once
