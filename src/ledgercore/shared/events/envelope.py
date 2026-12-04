"""Domain event envelope shared by producers and consumers."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ledgercore.shared.database.base import utcnow


@dataclass(frozen=True, slots=True)
class DomainEvent:
    """In-process representation of an outbox event."""

    event_id: uuid.UUID
    event_type: str
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any]
    occurred_at: datetime = field(default_factory=utcnow)
    organization_id: uuid.UUID | None = None
    correlation_id: str | None = None
    causation_id: str | None = None
    version: int = 1
    headers: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": str(self.event_id),
            "event_type": self.event_type,
            "aggregate_type": self.aggregate_type,
            "aggregate_id": self.aggregate_id,
            "payload": self.payload,
            "occurred_at": self.occurred_at.isoformat(),
            "organization_id": str(self.organization_id) if self.organization_id else None,
            "correlation_id": self.correlation_id,
            "causation_id": self.causation_id,
            "version": self.version,
            "headers": self.headers,
        }
