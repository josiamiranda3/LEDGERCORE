"""Audit service: append-only, hash-chained, PII-minimizing."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.audit.models import AuditLog
from ledgercore.shared.context import get_correlation_id, get_request_id
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.observability.logging import redact

#: Fields that must never reach the audit trail.
_FORBIDDEN_KEYS = frozenset(
    {
        "password",
        "password_hash",
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "secret_key",
        "webhook_secret",
        "api_key",
        "client_secret",
        "authorization",
        "card_number",
        "cvv",
    }
)


def _sanitize(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if payload is None:
        return None
    cleaned = {k: v for k, v in payload.items() if str(k).lower() not in _FORBIDDEN_KEYS}
    return redact(cleaned)


def compute_entry_hash(
    *,
    organization_id: uuid.UUID | None,
    sequence: int,
    actor_id: uuid.UUID | None,
    action: str,
    resource_type: str,
    resource_id: str | None,
    outcome: str,
    occurred_at: datetime,
    previous_hash: str | None,
    before_state: dict[str, Any] | None,
    after_state: dict[str, Any] | None,
) -> str:
    """Deterministic SHA-256 over the audit record content."""
    material = {
        "organization_id": str(organization_id) if organization_id else None,
        "sequence": sequence,
        "actor_id": str(actor_id) if actor_id else None,
        "action": action,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "outcome": outcome,
        "occurred_at": occurred_at.isoformat(),
        "previous_hash": previous_hash,
        "before_state": before_state,
        "after_state": after_state,
    }
    canonical = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    def _next_sequence(self, organization_id: uuid.UUID | None) -> int:
        stmt = select(AuditLog.sequence).order_by(AuditLog.sequence.desc()).limit(1)
        if organization_id is None:
            stmt = stmt.where(AuditLog.organization_id.is_(None))
        else:
            stmt = stmt.where(AuditLog.organization_id == organization_id)
        current = self.session.execute(stmt).scalar_one_or_none()
        return int(current or 0) + 1

    def _previous_hash(self, organization_id: uuid.UUID | None) -> str | None:
        stmt = select(AuditLog.entry_hash).order_by(AuditLog.sequence.desc()).limit(1)
        if organization_id is None:
            stmt = stmt.where(AuditLog.organization_id.is_(None))
        else:
            stmt = stmt.where(AuditLog.organization_id == organization_id)
        return self.session.execute(stmt).scalar_one_or_none()

    def record(
        self,
        *,
        action: str,
        resource_type: str,
        resource_id: str | uuid.UUID | None = None,
        organization_id: uuid.UUID | None = None,
        actor_id: uuid.UUID | None = None,
        actor_type: str = "USER",
        outcome: str = "SUCCESS",
        before_state: dict[str, Any] | None = None,
        after_state: dict[str, Any] | None = None,
        justification: str | None = None,
        origin: str | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AuditLog:
        """Append one audit record. Must be called inside the business txn."""
        occurred_at = utcnow()
        sequence = self._next_sequence(organization_id)
        previous_hash = self._previous_hash(organization_id)
        sanitized_before = _sanitize(before_state)
        sanitized_after = _sanitize(after_state)
        resource_id_str = str(resource_id) if resource_id is not None else None
        entry_hash = compute_entry_hash(
            organization_id=organization_id,
            sequence=sequence,
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id_str,
            outcome=outcome,
            occurred_at=occurred_at,
            previous_hash=previous_hash,
            before_state=sanitized_before,
            after_state=sanitized_after,
        )
        entry = AuditLog(
            organization_id=organization_id,
            sequence=sequence,
            actor_id=actor_id,
            actor_type=actor_type,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id_str,
            outcome=outcome,
            before_state=sanitized_before,
            after_state=sanitized_after,
            justification=justification,
            request_id=get_request_id(),
            correlation_id=get_correlation_id(),
            origin=origin,
            ip_address=ip_address,
            user_agent=user_agent,
            metadata_json=_sanitize(metadata),
            occurred_at=occurred_at,
            previous_hash=previous_hash,
            entry_hash=entry_hash,
        )
        self.session.add(entry)
        self.session.flush()
        return entry

    # ------------------------------------------------------------ integrity
    def verify_chain(
        self, organization_id: uuid.UUID | None = None, *, limit: int = 5000
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Recompute the hash chain and report the first broken link."""
        stmt = select(AuditLog).order_by(AuditLog.sequence)
        if organization_id is None:
            stmt = stmt.where(AuditLog.organization_id.is_(None))
        else:
            stmt = stmt.where(AuditLog.organization_id == organization_id)
        rows = list(self.session.execute(stmt.limit(limit)).scalars())
        problems: list[dict[str, Any]] = []
        previous: str | None = None
        for row in rows:
            expected = compute_entry_hash(
                organization_id=row.organization_id,
                sequence=row.sequence,
                actor_id=row.actor_id,
                action=row.action,
                resource_type=row.resource_type,
                resource_id=row.resource_id,
                outcome=row.outcome,
                occurred_at=row.occurred_at,
                previous_hash=row.previous_hash,
                before_state=row.before_state,
                after_state=row.after_state,
            )
            if row.previous_hash != previous:
                problems.append(
                    {
                        "id": str(row.id),
                        "sequence": row.sequence,
                        "issue": "previous_hash_mismatch",
                        "expected": previous,
                        "found": row.previous_hash,
                    }
                )
            if expected != row.entry_hash:
                problems.append(
                    {
                        "id": str(row.id),
                        "sequence": row.sequence,
                        "issue": "entry_hash_mismatch",
                        "expected": expected,
                        "found": row.entry_hash,
                    }
                )
            previous = row.entry_hash
        return (not problems), problems

    # ---------------------------------------------------------------- reads
    def list_logs(
        self,
        *,
        organization_id: uuid.UUID | None,
        action: str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        actor_id: uuid.UUID | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AuditLog], int]:
        from sqlalchemy import func

        conditions = [AuditLog.organization_id == organization_id]
        if action:
            conditions.append(AuditLog.action == action)
        if resource_type:
            conditions.append(AuditLog.resource_type == resource_type)
        if resource_id:
            conditions.append(AuditLog.resource_id == resource_id)
        if actor_id:
            conditions.append(AuditLog.actor_id == actor_id)
        if date_from:
            conditions.append(AuditLog.occurred_at >= date_from)
        if date_to:
            conditions.append(AuditLog.occurred_at <= date_to)
        total = self.session.execute(select(func.count(AuditLog.id)).where(*conditions)).scalar_one()
        rows = list(
            self.session.execute(
                select(AuditLog)
                .where(*conditions)
                .order_by(AuditLog.occurred_at.desc(), AuditLog.sequence.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        return rows, int(total)
