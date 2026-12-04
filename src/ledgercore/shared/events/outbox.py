"""Outbox writer and relay.

Writing: :func:`enqueue_event` is called inside the business transaction, so
the event commits atomically with the state change it describes.

Relaying: :class:`OutboxPublisher` claims a batch with
``SELECT ... FOR UPDATE SKIP LOCKED`` — the standard PostgreSQL pattern that
lets several worker processes drain the queue without processing the same row
twice or blocking each other.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.shared.context import get_correlation_id
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.models import DeadLetterEvent, EventStatus, OutboxEvent
from ledgercore.shared.events.types import EventType
from ledgercore.shared.money import DEFAULT_EXPONENT
from ledgercore.shared.observability.logging import get_logger
from ledgercore.shared.observability.metrics import metrics

logger = get_logger("events.outbox")

Handler = Callable[[OutboxEvent, Session], None]


def _json_safe(value: Any) -> Any:
    """Convert UUID/Decimal/datetime payload values into JSON-safe forms."""
    from datetime import date
    from decimal import Decimal

    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def enqueue_event(
    session: Session,
    *,
    event_type: EventType | str,
    aggregate_type: str,
    aggregate_id: str | uuid.UUID,
    payload: dict[str, Any],
    organization_id: uuid.UUID | None = None,
    headers: dict[str, Any] | None = None,
    deduplication_key: str | None = None,
    available_at: datetime | None = None,
    correlation_id: str | None = None,
    causation_id: str | None = None,
    settings: Settings | None = None,
) -> OutboxEvent:
    """Append an event to the outbox. Must be called inside a transaction."""
    settings = settings or get_settings()
    event = OutboxEvent(
        organization_id=organization_id,
        event_type=event_type.value if isinstance(event_type, EventType) else event_type,
        aggregate_type=aggregate_type,
        aggregate_id=str(aggregate_id),
        payload=_json_safe(payload),
        headers=_json_safe(headers) if headers else None,
        status=EventStatus.PENDING.value,
        attempts=0,
        max_attempts=settings.outbox_max_attempts,
        available_at=available_at or utcnow(),
        correlation_id=correlation_id or get_correlation_id(),
        causation_id=causation_id,
        deduplication_key=deduplication_key,
    )
    session.add(event)
    session.flush()
    return event


class OutboxPublisher:
    """Claims pending events and dispatches them to registered handlers."""

    def __init__(
        self,
        session: Session,
        handlers: dict[str, Handler] | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.session = session
        self.handlers = handlers or {}
        self.settings = settings or get_settings()
        self.logger = logger.bind(component="outbox_publisher")

    def register(self, event_type: EventType | str, handler: Handler) -> None:
        key = event_type.value if isinstance(event_type, EventType) else event_type
        self.handlers[key] = handler

    # ------------------------------------------------------------------ claim
    def claim_batch(self, limit: int | None = None) -> list[OutboxEvent]:
        """Lock a batch of due events using SKIP LOCKED."""
        limit = limit or self.settings.outbox_batch_size
        now = utcnow()
        stmt = (
            select(OutboxEvent)
            .where(
                OutboxEvent.status.in_((EventStatus.PENDING.value, EventStatus.FAILED.value)),
                OutboxEvent.available_at <= now,
            )
            .order_by(OutboxEvent.sequence.nulls_last(), OutboxEvent.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        events = list(self.session.execute(stmt).scalars())
        for event in events:
            event.status = EventStatus.PROCESSING.value
        self.session.flush()
        return events

    def _backoff(self, attempts: int) -> timedelta:
        base = self.settings.outbox_backoff_base_seconds
        cap = self.settings.outbox_backoff_max_seconds
        delay = min(cap, base * math.pow(2, max(0, attempts - 1)))
        return timedelta(seconds=delay)

    def _dead_letter(self, event: OutboxEvent, error: str) -> None:
        event.status = EventStatus.DEAD_LETTER.value
        event.last_error = error[:1000]
        self.session.add(
            DeadLetterEvent(
                outbox_event_id=event.id,
                event_type=event.event_type,
                aggregate_type=event.aggregate_type,
                aggregate_id=event.aggregate_id,
                payload=event.payload,
                attempts=event.attempts,
                last_error=error[:1000],
                dead_lettered_at=utcnow(),
            )
        )
        metrics.outbox_dead_lettered_total.labels(event_type=event.event_type).inc()
        self.logger.error(
            "outbox.dead_lettered", event_id=str(event.id), event_type=event.event_type, error=error
        )

    def publish_batch(self, limit: int | None = None) -> int:
        """Claim, dispatch and settle one batch. Returns the number published."""
        events = self.claim_batch(limit)
        if not events:
            return 0
        published = 0
        for event in events:
            event.attempts += 1
            try:
                handler = self.handlers.get(event.event_type)
                if handler is None:
                    # No local handler: the event is considered delivered once
                    # durably recorded (external relays may pick it up).
                    self.logger.debug("outbox.no_handler", event_type=event.event_type)
                else:
                    handler(event, self.session)
                event.status = EventStatus.PUBLISHED.value
                event.published_at = utcnow()
                event.last_error = None
                published += 1
                metrics.outbox_published_total.labels(event_type=event.event_type).inc()
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                event.last_error = error[:1000]
                metrics.outbox_failures_total.labels(event_type=event.event_type).inc()
                if event.attempts >= event.max_attempts:
                    self._dead_letter(event, error)
                else:
                    event.status = EventStatus.FAILED.value
                    event.available_at = utcnow() + self._backoff(event.attempts)
                self.logger.warning(
                    "outbox.dispatch_failed",
                    event_id=str(event.id),
                    event_type=event.event_type,
                    attempts=event.attempts,
                    error=error,
                )
        self.session.flush()
        return published

    # ------------------------------------------------------------- telemetry
    def backlog(self) -> tuple[int, float]:
        """Return ``(pending_count, oldest_age_seconds)`` for monitoring."""
        from sqlalchemy import func

        pending_statuses = (EventStatus.PENDING.value, EventStatus.FAILED.value)
        count, oldest = self.session.execute(
            select(func.count(OutboxEvent.id), func.min(OutboxEvent.created_at)).where(
                OutboxEvent.status.in_(pending_statuses)
            )
        ).one()
        age = (utcnow() - oldest).total_seconds() if oldest else 0.0
        return int(count or 0), max(0.0, age)

    def refresh_metrics(self) -> None:
        count, age = self.backlog()
        metrics.outbox_backlog.set(count)
        metrics.outbox_oldest_age.set(age)

    # --------------------------------------------------------------- replay
    def replay_dead_letters(self, event_ids: Sequence[uuid.UUID] | None = None) -> int:
        stmt = select(DeadLetterEvent).where(DeadLetterEvent.resolved.is_(False))
        if event_ids:
            stmt = stmt.where(DeadLetterEvent.outbox_event_id.in_(event_ids))
        letters = list(self.session.execute(stmt).scalars())
        for letter in letters:
            self.session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == letter.outbox_event_id)
                .values(
                    status=EventStatus.PENDING.value,
                    attempts=0,
                    available_at=utcnow(),
                )
            )
            letter.resolved = True
            letter.replayed_at = utcnow()
        self.session.flush()
        return len(letters)


def unused_default_exponent() -> int:  # pragma: no cover - keeps import contract stable
    return DEFAULT_EXPONENT
