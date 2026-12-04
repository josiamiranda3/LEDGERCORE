"""Transactional outbox + inbox (idempotent consumers).

Events are written in the *same* database transaction as the business change,
so a committed business fact always has its event and an uncommitted one never
does (ADR-008). Delivery is at-least-once; consumers are idempotent through
``inbox_events`` with a unique ``(consumer, event_id)`` key.
"""

from __future__ import annotations

from ledgercore.shared.events.envelope import DomainEvent
from ledgercore.shared.events.models import EventStatus, InboxEvent, OutboxEvent
from ledgercore.shared.events.outbox import OutboxPublisher, enqueue_event
from ledgercore.shared.events.types import EventType

__all__ = [
    "DomainEvent",
    "EventStatus",
    "EventType",
    "InboxEvent",
    "OutboxEvent",
    "OutboxPublisher",
    "enqueue_event",
]
