"""The protocol registry: immutable versions with lineage and an append-only history.

Proposing never activates. A proposal whose source fails validation is stored, not
discarded, as a quarantined version with the reasons, and never reaches the
sandbox. Every later outcome (tests, sandbox failures, negotiation, evaluation,
activation, rollback) is an event against the version. Versions are immutable in
the database itself: a change is a new version whose parent is the old one.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ace.codecs.validation import Problem, validate_source
from ace.db import models as m
from ace.store import ArtifactStore

ABI_VERSION = 1


def version_hash(
    source: str, schema: dict[str, Any], dictionary: bytes | None, abi: int = ABI_VERSION
) -> str:
    """SHA-256 identifying a version's content (docs/protocol-abi.md)."""
    canonical = json.dumps(
        {
            "abi": abi,
            "source": source,
            "schema": schema,
            "dictionary": hashlib.sha256(dictionary).hexdigest() if dictionary else None,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class Proposal:
    version_id: uuid.UUID
    version_hash: str
    status: str
    created: bool
    problems: tuple[Problem, ...] = ()


class Registry:
    def __init__(self, session: Session, store: ArtifactStore, actor: str = "agent") -> None:
        self.session = session
        self.store = store
        self.actor = actor

    def _artifact(self, data: bytes, media_type: str) -> str:
        digest = self.store.put(data)
        self.session.execute(
            insert(m.Artifact)
            .values(hash=digest, size_bytes=len(data), media_type=media_type)
            .on_conflict_do_nothing(index_elements=["hash"])
        )
        return digest

    def record(self, version_id: uuid.UUID, kind: str, details: dict[str, Any]) -> None:
        self.session.add(
            m.ProtocolEvent(
                protocol_version_id=version_id, kind=kind, actor=self.actor, details=details
            )
        )
        self.session.flush()

    def propose(
        self,
        population_id: uuid.UUID,
        source: str,
        schema: dict[str, Any],
        *,
        parent_id: uuid.UUID | None = None,
        rationale: str = "",
        dictionary: bytes | None = None,
        proposed_by: uuid.UUID | None = None,
    ) -> Proposal:
        """Register an immutable candidate. Never activates. Re-proposing identical
        content in the same population returns the existing version."""
        digest = version_hash(source, schema, dictionary)
        existing = self.session.execute(
            select(m.ProtocolVersion.id, m.ProtocolVersion.status).where(
                m.ProtocolVersion.population_id == population_id,
                m.ProtocolVersion.version_hash == digest,
            )
        ).one_or_none()
        if existing is not None:
            return Proposal(existing.id, digest, existing.status, created=False)
        if parent_id is not None:
            parent_pop = self.session.scalar(
                select(m.ProtocolVersion.population_id).where(m.ProtocolVersion.id == parent_id)
            )
            if parent_pop != population_id:
                raise ValueError("a parent must be a version of the same population")
        problems = tuple(validate_source(source))
        status = "quarantined" if problems else "candidate"
        version = m.ProtocolVersion(
            id=uuid.uuid4(),
            population_id=population_id,
            parent_id=parent_id,
            version_hash=digest,
            abi_version=ABI_VERSION,
            source_artifact_hash=self._artifact(source.encode(), "text/x-python; charset=utf-8"),
            dictionary_artifact_hash=(
                self._artifact(dictionary, "application/octet-stream") if dictionary else None
            ),
            schema=schema,
            rationale=rationale,
            proposed_by_agent_id=proposed_by,
            status=status,
        )
        self.session.add(version)
        self.session.flush()
        self.record(version.id, "proposed", {"parent_id": str(parent_id) if parent_id else None})
        if problems:
            self.record(
                version.id,
                "quarantined",
                {
                    "stage": "validation",
                    "problems": [
                        {"code": p.code, "message": p.message, "line": p.line} for p in problems
                    ],
                },
            )
        return Proposal(version.id, digest, status, created=True, problems=problems)

    def log_failure(self, version_id: uuid.UUID, stage: str, code: str, message: str) -> None:
        """Record a sandbox or test failure against the candidate."""
        self.record(version_id, "failed", {"stage": stage, "code": code, "message": message})

    def source(self, version_id: uuid.UUID) -> str:
        digest = self.session.scalar(
            select(m.ProtocolVersion.source_artifact_hash).where(m.ProtocolVersion.id == version_id)
        )
        if digest is None:
            raise LookupError(f"no protocol version {version_id}")
        return self.store.get(digest).decode()

    def lineage(self, version_id: uuid.UUID) -> list[uuid.UUID]:
        """The version and its ancestors, nearest first, ending at the root."""
        rows = self.session.execute(
            text(
                "WITH RECURSIVE up(id, parent_id, depth) AS ("
                " SELECT id, parent_id, 0 FROM protocol_versions WHERE id = :v"
                " UNION ALL"
                " SELECT p.id, p.parent_id, up.depth + 1 FROM protocol_versions p"
                " JOIN up ON p.id = up.parent_id WHERE up.depth < 10000)"
                " SELECT id FROM up ORDER BY depth"
            ),
            {"v": version_id},
        ).scalars()
        return list(rows)

    def history(self, version_id: uuid.UUID) -> list[m.ProtocolEvent]:
        return list(
            self.session.scalars(
                select(m.ProtocolEvent)
                .where(m.ProtocolEvent.protocol_version_id == version_id)
                .order_by(m.ProtocolEvent.seq)
            )
        )

    def active(self, population_id: uuid.UUID) -> uuid.UUID | None:
        return self.session.scalar(
            select(m.ActiveProtocol.protocol_version_id).where(
                m.ActiveProtocol.population_id == population_id
            )
        )
