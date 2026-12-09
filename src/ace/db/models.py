"""The persisted experiment entities.

Every reference to an immutable artifact is the artifact's SHA-256 content hash, a
foreign key to ``artifacts.hash``. No row stores a path or URL to mutable storage.

Hidden task answers live in ``task_answers``, apart from ``tasks``, so the evaluator
can be given access that agents never have (ACE-35).
"""

import uuid
from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

SHA256_HEX = "^[0-9a-f]{64}$"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)
    type_annotation_map: ClassVar[dict[Any, Any]] = {
        dict[str, Any]: JSONB,
        uuid.UUID: UUID(as_uuid=True),
    }


def _id() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


def _artifact(nullable: bool = False) -> Mapped[str]:
    return mapped_column(
        String(64), ForeignKey("artifacts.hash", ondelete="RESTRICT"), nullable=nullable
    )


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Artifact(Base):
    """An immutable blob, addressed by the SHA-256 of its bytes."""

    __tablename__ = "artifacts"
    __table_args__ = (CheckConstraint(f"hash ~ '{SHA256_HEX}'", name="hash_is_sha256"),)

    hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    media_type: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = _created()


class Experiment(Base):
    __tablename__ = "experiments"

    id: Mapped[uuid.UUID] = _id()
    name: Mapped[str] = mapped_column(String(255))
    config: Mapped[dict[str, Any]]
    config_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = _created()


RUN_STATUSES = ("pending", "running", "paused", "succeeded", "failed", "cancelled")


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint(_in("status", RUN_STATUSES), name="status_known"),
        Index("ix_runs_status_created_at", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = _id()
    experiment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("experiments.id"))
    arm: Mapped[str] = mapped_column(String(64))
    seed: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True)
    config_hash: Mapped[str] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    worker_id: Mapped[str | None] = mapped_column(String(255))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    """Set when the run's protocol is final; the final test set opens only after it."""
    plan: Mapped[dict[str, Any] | None]
    """What a launched run executes (``ace.launch``): arm label, split, task ids."""
    pause_requested: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = _created()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


RUN_EVENTS = (
    "submitted",
    "pause_requested",
    "paused",
    "resume_requested",
    "resumed",
    "cancel_requested",
    "cancelled",
    "episode",
    "generation",
    "finished",
)


class RunEvent(Base):
    """Append-only log of a run's control and progress (trigger)."""

    __tablename__ = "run_events"
    __table_args__ = (
        CheckConstraint(_in("kind", RUN_EVENTS), name="kind_known"),
        Index("ix_run_events_run_id_id", "run_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"))
    kind: Mapped[str] = mapped_column(String(32))
    detail: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'"))
    created_at: Mapped[datetime] = _created()


class Population(Base):
    __tablename__ = "populations"
    __table_args__ = (UniqueConstraint("experiment_id", "name"),)

    id: Mapped[uuid.UUID] = _id()
    experiment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("experiments.id"))
    name: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = _created()


AGENT_ROLES = ("sender", "receiver", "observer")


class Agent(Base):
    __tablename__ = "agents"
    __table_args__ = (CheckConstraint(_in("role", AGENT_ROLES), name="role_known"),)

    id: Mapped[uuid.UUID] = _id()
    population_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("populations.id"))
    role: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = _created()


SPLITS = ("train", "validation", "test")


class Task(Base):
    """What each side sees. The answer is in ``task_answers``, never here."""

    __tablename__ = "tasks"
    __table_args__ = (CheckConstraint(_in("split", SPLITS), name="split_known"),)

    id: Mapped[uuid.UUID] = _id()
    family: Mapped[str] = mapped_column(String(64))
    generator_version: Mapped[str] = mapped_column(String(64))
    seed: Mapped[int] = mapped_column(BigInteger)
    split: Mapped[str] = mapped_column(String(16))
    sender_view: Mapped[dict[str, Any]]
    receiver_view: Mapped[dict[str, Any]]
    created_at: Mapped[datetime] = _created()


class TaskAnswer(Base):
    """The hidden answer to a task, readable by the evaluator alone."""

    __tablename__ = "task_answers"

    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    answer: Mapped[dict[str, Any]]


PROTOCOL_STATUSES = ("candidate", "active", "retired", "rejected", "quarantined")


class ProtocolVersion(Base):
    """An immutable protocol version. Changes are new versions with a parent.

    A trigger (migration f3b7d9a1c5e2) refuses any change to a version's content and
    any delete; only ``status`` may change, and only the evaluator may make a
    version active."""

    __tablename__ = "protocol_versions"
    __table_args__ = (
        CheckConstraint(_in("status", PROTOCOL_STATUSES), name="status_known"),
        CheckConstraint(f"version_hash ~ '{SHA256_HEX}'", name="version_hash_is_sha256"),
        UniqueConstraint("population_id", "version_hash"),
    )

    id: Mapped[uuid.UUID] = _id()
    population_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("populations.id"))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("protocol_versions.id"))
    version_hash: Mapped[str] = mapped_column(String(64))
    abi_version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    rationale: Mapped[str] = mapped_column(Text, server_default="")
    proposed_by_agent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agents.id"))
    source_artifact_hash: Mapped[str] = _artifact()
    dictionary_artifact_hash: Mapped[str | None] = _artifact(nullable=True)
    schema: Mapped[dict[str, Any]]
    compatibility: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(String(16), server_default="candidate")
    created_at: Mapped[datetime] = _created()


PROTOCOL_EVENTS = (
    "proposed",
    "quarantined",
    "tested",
    "failed",
    "negotiated",
    "promotion_requested",
    "evaluated",
    "activated",
    "rolled_back",
    "rejected",
    "migrated",
)


class ProtocolEvent(Base):
    """Append-only history of a protocol version: proposals, quarantines, test and
    sandbox failures, negotiation, evaluation, activation and rollback."""

    __tablename__ = "protocol_events"
    __table_args__ = (CheckConstraint(_in("kind", PROTOCOL_EVENTS), name="kind_known"),)

    id: Mapped[uuid.UUID] = _id()
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), unique=True)
    """Insertion order: events of one transaction share a timestamp, never a seq."""
    protocol_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("protocol_versions.id"))
    kind: Mapped[str] = mapped_column(String(24))
    actor: Mapped[str] = mapped_column(String(64))
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = _created()


class ActiveProtocol(Base):
    """The one active protocol version of a population. One row, updated in a single
    statement, so a reader sees the old version or the new one, never a mix. Only the
    evaluator role may write it (trigger)."""

    __tablename__ = "active_protocols"

    population_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("populations.id"), primary_key=True)
    protocol_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("protocol_versions.id"))
    activated_at: Mapped[datetime] = _created()


class ApprovedFeedback(Base):
    """Aggregates the evaluator releases to a population. Only the evaluator writes
    them (trigger); they never hold answers or per-task outcomes."""

    __tablename__ = "approved_feedback"

    id: Mapped[uuid.UUID] = _id()
    population_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("populations.id"))
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True))
    aggregates: Mapped[dict[str, Any]]
    created_at: Mapped[datetime] = _created()


STOP_REASONS = ("max_generations", "budget", "plateau", "cancelled")


class Generation(Base):
    """The archive of one evolution generation (ace.evolution). Agents cannot read it."""

    __tablename__ = "generations"
    __table_args__ = (
        UniqueConstraint("run_id", "population_id", "number"),
        CheckConstraint(
            "stop_reason IS NULL OR " + _in("stop_reason", STOP_REASONS), name="stop_reason_known"
        ),
    )

    id: Mapped[uuid.UUID] = _id()
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"))
    population_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("populations.id"))
    number: Mapped[int] = mapped_column(Integer)
    seed: Mapped[int] = mapped_column(BigInteger)
    active_before_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("protocol_versions.id"))
    active_after_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("protocol_versions.id"))
    record: Mapped[dict[str, Any]]
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = _created()


class ArtifactBlob(Base):
    """An artifact's bytes (``ace.store.DbStore``). Immutable (trigger); owner only."""

    __tablename__ = "artifact_blobs"
    __table_args__ = (CheckConstraint(f"hash ~ '{SHA256_HEX}'", name="hash_is_sha256"),)

    hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = _created()


class Episode(Base):
    __tablename__ = "episodes"

    id: Mapped[uuid.UUID] = _id()
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"))
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    protocol_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("protocol_versions.id")
    )
    action: Mapped[dict[str, Any] | None]
    """What the receiver did (its choice or reconstruction). The evaluator scores it."""
    repro: Mapped[dict[str, Any] | None]
    """Reproducibility metadata (``ace.repro``). Required for every episode recorded
    since migration e2a6c8f0b4d1; a check constraint enforces its sections."""
    trace_artifact_hash: Mapped[str | None] = _artifact(nullable=True)
    started_at: Mapped[datetime] = _created()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("episode_id", "seq"),
        CheckConstraint(
            "framing_bytes >= 0 AND wire_bytes >= framing_bytes", name="wire_includes_framing"
        ),
        CheckConstraint("outcome IN ('delivered', 'truncated')", name="outcome_known"),
    )

    id: Mapped[uuid.UUID] = _id()
    episode_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("episodes.id"))
    seq: Mapped[int] = mapped_column(Integer)
    sender_agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agents.id"))
    recipient_agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agents.id"))
    protocol_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("protocol_versions.id")
    )
    payload_artifact_hash: Mapped[str] = _artifact()
    raw_bytes: Mapped[int] = mapped_column(Integer)
    """The payload before framing and codec. A compressing codec may send fewer."""
    wire_bytes: Mapped[int] = mapped_column(Integer)
    """Everything transmitted, framing and version header included."""
    framing_bytes: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    codec: Mapped[str] = mapped_column(String(64), server_default="text")
    outcome: Mapped[str] = mapped_column(String(16), server_default="delivered")
    created_at: Mapped[datetime] = _created()


PROPOSAL_STATUSES = ("proposed", "tested", "negotiating", "submitted", "promoted", "rejected")


class Proposal(Base):
    __tablename__ = "proposals"
    __table_args__ = (CheckConstraint(_in("status", PROPOSAL_STATUSES), name="status_known"),)

    id: Mapped[uuid.UUID] = _id()
    protocol_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("protocol_versions.id"))
    parent_version_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("protocol_versions.id"))
    proposer_agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agents.id"))
    co_proposers: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    """Agent ids of a joint proposal's other authors; each must accept it in negotiation
    before the evaluator will promote it."""
    rationale: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), server_default="proposed")
    created_at: Mapped[datetime] = _created()


NEGOTIATION_DECISIONS = ("accept", "reject")


class Negotiation(Base):
    __tablename__ = "negotiations"
    __table_args__ = (
        CheckConstraint(_in("decision", NEGOTIATION_DECISIONS), name="decision_known"),
    )

    id: Mapped[uuid.UUID] = _id()
    proposal_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("proposals.id"))
    peer_agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agents.id"))
    decision: Mapped[str] = mapped_column(String(8))
    traffic_bytes: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = _created()


EVALUATION_DECISIONS = ("promote", "reject", "quarantine", "pending")


class Evaluation(Base):
    __tablename__ = "evaluations"
    __table_args__ = (
        CheckConstraint(_in("split", SPLITS), name="split_known"),
        CheckConstraint(_in("decision", EVALUATION_DECISIONS), name="decision_known"),
    )

    id: Mapped[uuid.UUID] = _id()
    protocol_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("protocol_versions.id"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"))
    split: Mapped[str] = mapped_column(String(16))
    accuracy: Mapped[float | None] = mapped_column(Double)
    decision: Mapped[str] = mapped_column(String(16), server_default="pending")
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = _created()


OPERATOR_DECISIONS = ("approve", "decline")


class OperatorDecision(Base):
    """An operator's approval or decline of a pending evaluation (manual approval).
    The evaluator acts on it; the operator never activates anything directly."""

    __tablename__ = "operator_decisions"
    __table_args__ = (CheckConstraint(_in("decision", OPERATOR_DECISIONS), name="decision_known"),)

    id: Mapped[uuid.UUID] = _id()
    evaluation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("evaluations.id"), unique=True)
    decision: Mapped[str] = mapped_column(String(8))
    operator: Mapped[str] = mapped_column(String(255))
    note: Mapped[str] = mapped_column(Text, server_default="")
    created_at: Mapped[datetime] = _created()


class Score(Base):
    """The evaluator's score for one episode. Only the evaluator role may write it
    (enforced by a trigger, see migration c4e8a1f6d3b2)."""

    __tablename__ = "scores"
    __table_args__ = (
        CheckConstraint("accuracy >= 0 AND accuracy <= 1", name="accuracy_is_a_fraction"),
    )

    episode_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("episodes.id"), primary_key=True)
    success: Mapped[bool] = mapped_column(Boolean)
    accuracy: Mapped[float] = mapped_column(Double)
    fields: Mapped[dict[str, Any]]
    scorer: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = _created()


PROVENANCES = ("provider_reported", "measured", "estimated", "missing")


class Metric(Base):
    """One measurement. A metric that could not be measured has provenance
    ``missing`` and a NULL value, never zero."""

    __tablename__ = "metrics"
    __table_args__ = (
        CheckConstraint(_in("provenance", PROVENANCES), name="provenance_known"),
        CheckConstraint("(provenance = 'missing') = (value IS NULL)", name="missing_iff_no_value"),
    )

    id: Mapped[uuid.UUID] = _id()
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"))
    episode_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("episodes.id"))
    message_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("messages.id"))
    name: Mapped[str] = mapped_column(String(128))
    value: Mapped[float | None] = mapped_column(Double)
    unit: Mapped[str] = mapped_column(String(32))
    provenance: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = _created()
