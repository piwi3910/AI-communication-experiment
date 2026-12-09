"""Candidate evaluation and promotion against PostgreSQL, as the evaluator role,
with scripted trials standing in for agents."""

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ace.codecs import reference_codec
from ace.config import Promotion
from ace.db import models as m
from ace.evaluator import candidates as cand
from ace.evaluator.candidates import PublicTask, Trial, apply_operator_decision, evaluate_candidate
from ace.evaluator.promotion import PromotionRefused, activate
from ace.registry import Registry
from ace.store import FileStore

pytestmark = pytest.mark.integration
REFERENCE = Path(reference_codec.__file__).read_text()
Behaviour = Callable[[PublicTask], Trial]


def exact(wire: float) -> Behaviour:
    return lambda t: Trial({"id": t.sender_view["target"]}, wire, 0, 0.01, 0.0)


def lossy(wire: float, every: int) -> Behaviour:
    def run(t: PublicTask) -> Trial:
        n = int(t.sender_view["target"].split("-")[1])
        return Trial(
            {"id": "wrong" if n % every == 0 else t.sender_view["target"]}, wire, 0, 0.01, 0.0
        )

    return run


class Scripted:
    """Trials by version: never sees an answer, only the public views."""

    def __init__(self, by_version: dict[uuid.UUID | None, Behaviour]) -> None:
        self.by_version = by_version
        self.seen: list[PublicTask] = []

    def run(self, version_id: uuid.UUID | None, task: PublicTask) -> Trial:
        self.seen.append(task)
        return self.by_version[version_id](task)


class World:
    def __init__(self, engine: Engine, store: FileStore) -> None:
        self.engine = engine
        self.store = store
        with Session(engine) as s, s.begin():
            exp = m.Experiment(id=uuid.uuid4(), name="eval", config={}, config_hash="h")
            s.add(exp)
            s.flush()
            self.population = uuid.uuid4()
            s.add(m.Population(id=self.population, experiment_id=exp.id, name="p"))
            s.flush()
            self.a, self.b = uuid.uuid4(), uuid.uuid4()
            for aid in (self.a, self.b):
                s.add(m.Agent(id=aid, population_id=self.population, role="sender", model="x"))
            self.run = uuid.uuid4()
            s.execute(
                text(
                    "insert into runs (id, experiment_id, arm, seed, config_hash, "
                    "idempotency_key) values (:i, :e, 'D', 1, 'h', :k)"
                ),
                {"i": self.run, "e": exp.id, "k": uuid.uuid4().hex},
            )
            self.validation = [self._task(s, n, "validation") for n in range(1, 61)]
            self.test_task = self._task(s, 99, "test")

    @staticmethod
    def _task(s: Session, n: int, split: str) -> uuid.UUID:
        tid = uuid.uuid4()
        s.execute(
            text(
                "insert into tasks (id, family, generator_version, seed, split, sender_view, "
                "receiver_view) values (:i, 'referential', 'scripted', :n, :s, :v, '{}')"
            ),
            {"i": tid, "n": n, "s": split, "v": json.dumps({"target": f"obj-{n}"})},
        )
        s.execute(
            text("insert into task_answers (task_id, answer) values (:t, :a)"),
            {"t": tid, "a": json.dumps({"id": f"obj-{n}"})},
        )
        return tid

    def propose(
        self,
        tag: str,
        parent: uuid.UUID | None = None,
        *,
        co: list[str] | None = None,
        dictionary: bytes | None = None,
    ) -> uuid.UUID:
        with Session(self.engine) as s, s.begin():
            p = Registry(s, self.store).propose(
                self.population,
                REFERENCE + f"\n# {tag}\n",
                {},
                parent_id=parent,
                dictionary=dictionary,
            )
            s.add(
                m.Proposal(
                    protocol_version_id=p.version_id,
                    proposer_agent_id=self.a,
                    co_proposers=co or [],
                    rationale=tag,
                )
            )
            return p.version_id

    def negotiate(
        self, version: uuid.UUID, peer: uuid.UUID, decision: str, traffic: int = 40
    ) -> None:
        with Session(self.engine) as s, s.begin():
            proposal = s.scalar(
                select(m.Proposal.id).where(m.Proposal.protocol_version_id == version)
            )
            s.add(
                m.Negotiation(
                    proposal_id=proposal,
                    peer_agent_id=peer,
                    decision=decision,
                    traffic_bytes=traffic,
                )
            )

    def evaluator(self) -> Session:
        s = Session(self.engine)
        s.execute(text("SET LOCAL ROLE ace_evaluator"))
        return s

    def evaluate(
        self,
        version: uuid.UUID,
        trials: Scripted,
        rules: Promotion | None = None,
        tasks: list[uuid.UUID] | None = None,
    ) -> cand.CandidateResult:
        s = self.evaluator()
        try:
            r = evaluate_candidate(
                s,
                population_id=self.population,
                candidate_id=version,
                run_id=self.run,
                task_ids=tasks or self.validation,
                trials=trials,
                rules=rules or Promotion(),
            )
            s.commit()
            return r
        finally:
            s.close()

    def seed_active(self) -> uuid.UUID:
        root = self.propose("root")
        s = self.evaluator()
        activate(s, self.population, root, {"seed": True})
        s.commit()
        s.close()
        return root

    def active(self) -> uuid.UUID | None:
        with Session(self.engine) as s:
            return Registry(s, self.store).active(self.population)

    def status(self, v: uuid.UUID) -> str:
        with Session(self.engine) as s:
            return s.get_one(m.ProtocolVersion, v).status


@pytest.fixture
def world(migrated_engine: Engine, tmp_path: Path) -> World:
    return World(migrated_engine, FileStore(tmp_path / "a"))


def test_an_improvement_at_equal_accuracy_is_promoted_with_every_objective_reported(
    world: World,
) -> None:
    root = world.seed_active()
    better = world.propose("better", root)
    trials = Scripted({root: exact(100), better: exact(60)})
    r = world.evaluate(better, trials)
    assert r.decision == "promote" and world.active() == better
    assert all("answer" not in json.dumps(t.__dict__, default=str) for t in trials.seen)
    with Session(world.engine) as s:
        ev = s.scalar(select(m.Evaluation).where(m.Evaluation.protocol_version_id == better))
        assert ev is not None and ev.decision == "promote" and ev.accuracy == 1.0
        assert set(ev.details["objectives"]) == {"wire_bytes", "tokens", "latency_seconds", "cost"}
        assert ev.details["objectives"]["wire_bytes"]["relative"] == pytest.approx(0.4)
        assert ev.details["pareto_optimal"]["candidate"] is True
        assert ev.details["rules"]["weights"] == {"wire_bytes": 1.0}


def test_a_regression_is_rejected_and_stays_in_the_lineage(world: World) -> None:
    root = world.seed_active()
    worse = world.propose("worse", root)
    r = world.evaluate(worse, Scripted({root: exact(100), worse: lossy(20, every=5)}))
    assert r.decision == "reject" and "accuracy floor" in r.reasons[0]
    assert world.active() == root and world.status(worse) == "rejected"
    with Session(world.engine) as s:
        reg = Registry(s, world.store)
        assert reg.lineage(worse) == [worse, root]
        assert reg.history(worse)[-1].kind == "rejected"


def test_a_peer_rejection_blocks_promotion_for_the_pair(world: World) -> None:
    root = world.seed_active()
    v = world.propose("better", root)
    world.negotiate(v, world.b, "reject")
    r = world.evaluate(v, Scripted({root: exact(100), v: exact(10)}))
    assert r.decision == "reject" and "rejected in negotiation" in r.reasons[0]
    assert world.active() == root


def test_a_joint_proposal_needs_every_co_proposer(world: World) -> None:
    root = world.seed_active()
    joint = world.propose("joint", root, co=[str(world.b)])
    first = world.evaluate(joint, Scripted({root: exact(100), joint: exact(50)}))
    assert first.decision == "reject" and "co-proposer" in first.reasons[0]
    again = world.propose("joint-2", root, co=[str(world.b)])
    world.negotiate(again, world.b, "accept")
    assert (
        world.evaluate(again, Scripted({root: exact(100), again: exact(50)})).decision == "promote"
    )


def test_negotiation_and_dictionary_bytes_count_against_the_candidate(world: World) -> None:
    root = world.seed_active()
    v = world.propose("costly", root, dictionary=b"d" * 300)
    world.negotiate(v, world.b, "accept", traffic=200)
    rules = Promotion(amortize_over_messages=10)  # 500 one-time bytes: +50 per message
    r = world.evaluate(v, Scripted({root: exact(100), v: exact(60)}), rules)
    assert r.decision == "reject"
    assert r.verdict is not None and r.verdict.objectives["wire_bytes"].candidate == pytest.approx(
        110
    )
    with Session(world.engine) as s:
        ev = s.scalar(select(m.Evaluation.details).where(m.Evaluation.protocol_version_id == v))
    assert ev is not None and ev["one_time_bytes"] == {"dictionary": 300, "negotiation": 200}


def test_an_unsafe_candidate_is_quarantined_with_the_reason(world: World) -> None:
    root = world.seed_active()
    v = world.propose("spins", root)
    spin: Behaviour = lambda t: Trial(None, 0, sandbox_error="E_FUEL")  # noqa: E731
    r = world.evaluate(v, Scripted({root: exact(100), v: spin}))
    assert r.decision == "quarantine" and "E_FUEL" in r.reasons[0]
    assert world.status(v) == "quarantined"
    with Session(world.engine) as s:
        kinds = [e.kind for e in Registry(s, world.store).history(v)]
    assert "quarantined" in kinds


def test_the_final_test_set_never_informs_promotion(world: World) -> None:
    root = world.seed_active()
    v = world.propose("x", root)
    with pytest.raises(PromotionRefused, match="only validation"):
        world.evaluate(
            v, Scripted({root: exact(1), v: exact(1)}), tasks=[*world.validation, world.test_task]
        )


def test_manual_approval_waits_for_an_operator(world: World) -> None:
    root = world.seed_active()
    rules = Promotion(manual_approval=True)
    good, other = world.propose("good", root), world.propose("other", root)
    r = world.evaluate(good, Scripted({root: exact(100), good: exact(50)}), rules)
    assert r.decision == "pending" and world.active() == root
    s = world.evaluator()
    assert apply_operator_decision(s, r.evaluation_id) == "pending"  # type: ignore[arg-type]
    s.commit()
    with Session(world.engine) as o, o.begin():  # the operator (administrator role)
        o.add(m.OperatorDecision(evaluation_id=r.evaluation_id, decision="approve", operator="ops"))
    s = world.evaluator()
    assert apply_operator_decision(s, r.evaluation_id) == "promote"  # type: ignore[arg-type]
    s.commit()
    assert world.active() == good
    r2 = world.evaluate(other, Scripted({good: exact(50), other: exact(25)}), rules)
    with Session(world.engine) as o, o.begin():
        o.add(
            m.OperatorDecision(evaluation_id=r2.evaluation_id, decision="decline", operator="ops")
        )
    s = world.evaluator()
    assert apply_operator_decision(s, r2.evaluation_id) == "reject"  # type: ignore[arg-type]
    s.commit()
    assert world.active() == good and world.status(other) == "rejected"


def test_promotion_is_all_or_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    root = world.seed_active()
    v = world.propose("better", root)

    def broken(*a: Any, **k: Any) -> None:
        raise RuntimeError("activation failed")

    monkeypatch.setattr(cand, "activate", broken)
    with pytest.raises(RuntimeError):
        world.evaluate(v, Scripted({root: exact(100), v: exact(50)}))
    assert world.active() == root and world.status(v) == "candidate"
    with Session(world.engine) as s:
        assert s.scalar(select(m.Evaluation).where(m.Evaluation.protocol_version_id == v)) is None
        assert [e.kind for e in Registry(s, world.store).history(v)] == ["proposed"]


def test_only_the_evaluator_can_evaluate(world: World) -> None:
    """A controller role with every table privilege is still refused by the trigger."""
    root = world.seed_active()
    v = world.propose("better", root)
    with Session(world.engine) as s, s.begin():
        schema = s.scalar(text("select quote_ident(current_schema())"))
        s.execute(text("grant usage on schema " + str(schema) + " to ace_test_controller"))
        s.execute(
            text("grant all on all tables in schema " + str(schema) + " to ace_test_controller")
        )
    s = Session(world.engine)
    s.execute(text("SET LOCAL ROLE ace_test_controller"))
    try:
        with pytest.raises(DBAPIError, match="evaluator"):
            evaluate_candidate(
                s,
                population_id=world.population,
                candidate_id=v,
                run_id=world.run,
                task_ids=world.validation,
                trials=Scripted({root: exact(9), v: exact(1)}),
                rules=Promotion(),
            )
    finally:
        s.rollback()
        s.close()
    assert world.active() == root and world.status(v) == "candidate"
