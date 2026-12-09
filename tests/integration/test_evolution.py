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
