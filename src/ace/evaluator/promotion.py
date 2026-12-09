"""Promotion: the only path that activates a protocol version, run by the evaluator.

Activation happens in one transaction: the population's single active-pointer row
is locked and switched, statuses change, and an event is written, so a reader sees
the old version or the new one, never a mix. Rollback returns to the last
known-good version: the most recent earlier activation that was not itself rolled
back. The database refuses both operations to any role but the evaluator's.
"""

import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ace.db import models as m

ACTOR = "evaluator"


class PromotionRefused(Exception):
    pass


def _event(session: Session, version_id: uuid.UUID, kind: str, details: dict[str, Any]) -> None:
    session.add(
        m.ProtocolEvent(protocol_version_id=version_id, kind=kind, actor=ACTOR, details=details)
    )


def activate(
    session: Session, population_id: uuid.UUID, version_id: uuid.UUID, evidence: dict[str, Any]
) -> uuid.UUID | None:
    """Make ``version_id`` the population's active version. Returns the version it
    replaced. ``evidence`` is the evaluation that justified it."""
    version = session.execute(
        select(m.ProtocolVersion.population_id, m.ProtocolVersion.status)
        .where(m.ProtocolVersion.id == version_id)
        .with_for_update()
    ).one_or_none()
    if version is None or version.population_id != population_id:
        raise PromotionRefused("the version is not part of this population")
    if version.status not in ("candidate", "retired"):
        raise PromotionRefused(f"a {version.status} version cannot be activated")
    current = session.scalar(
        select(m.ActiveProtocol.protocol_version_id)
        .where(m.ActiveProtocol.population_id == population_id)
        .with_for_update()
    )
    if current == version_id:
        return current
    session.execute(
        insert(m.ActiveProtocol)
        .values(population_id=population_id, protocol_version_id=version_id)
        .on_conflict_do_update(
            index_elements=["population_id"],
            set_={"protocol_version_id": version_id, "activated_at": func.now()},
        )
    )
    if current is not None:
        session.execute(
            update(m.ProtocolVersion)
            .where(m.ProtocolVersion.id == current)
            .values(status="retired")
        )
    session.execute(
        update(m.ProtocolVersion).where(m.ProtocolVersion.id == version_id).values(status="active")
    )
    _event(
        session,
        version_id,
        "activated",
        {"replaced": str(current) if current else None, "evidence": evidence},
    )
    session.flush()
    return current


def last_known_good(session: Session, population_id: uuid.UUID) -> uuid.UUID | None:
    """The most recent activation, before the current one, never rolled back."""
    current = session.scalar(
        select(m.ActiveProtocol.protocol_version_id).where(
            m.ActiveProtocol.population_id == population_id
        )
    )
    rolled_back = select(m.ProtocolEvent.protocol_version_id).where(
        m.ProtocolEvent.kind == "rolled_back"
    )
    return session.scalar(
        select(m.ProtocolEvent.protocol_version_id)
        .join(m.ProtocolVersion, m.ProtocolVersion.id == m.ProtocolEvent.protocol_version_id)
        .where(
            m.ProtocolVersion.population_id == population_id,
            m.ProtocolEvent.kind == "activated",
            m.ProtocolEvent.protocol_version_id != current,
            m.ProtocolEvent.protocol_version_id.not_in(rolled_back),
        )
        .order_by(m.ProtocolEvent.seq.desc())
        .limit(1)
    )


def rollback(session: Session, population_id: uuid.UUID, reason: str) -> uuid.UUID:
    """Restore the last known-good version and record why. Returns it."""
    current = session.scalar(
        select(m.ActiveProtocol.protocol_version_id)
        .where(m.ActiveProtocol.population_id == population_id)
        .with_for_update()
    )
    if current is None:
        raise PromotionRefused("nothing is active, so there is nothing to roll back")
    good = last_known_good(session, population_id)
    if good is None:
        raise PromotionRefused("no known-good version to roll back to")
    _event(session, current, "rolled_back", {"reason": reason, "restored": str(good)})
    session.execute(
        update(m.ProtocolVersion).where(m.ProtocolVersion.id == current).values(status="rejected")
    )
    session.execute(
        update(m.ActiveProtocol)
        .where(m.ActiveProtocol.population_id == population_id)
        .values(protocol_version_id=good, activated_at=func.now())
    )
    session.execute(
        update(m.ProtocolVersion).where(m.ProtocolVersion.id == good).values(status="active")
    )
    _event(session, good, "activated", {"restored_by_rollback_of": str(current)})
    session.flush()
    return good
