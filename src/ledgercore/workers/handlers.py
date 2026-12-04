"""Event handlers consumed by the outbox relay.

Handlers are the only place where a committed business fact turns into a
downstream side effect. They must therefore be **idempotent**: the outbox
guarantees at-least-once delivery, so the same event can be presented twice
(crash between handling and commit, or two relay instances racing).

Every handler records its work in ``inbox_events`` keyed by
``(consumer, event_id)``. A duplicate delivery is detected *before* the side
effect runs, and the unique constraint is the final arbiter if two workers
collide.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ledgercore.config import Settings
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.models import InboxEvent, OutboxEvent
from ledgercore.shared.events.types import EventType
from ledgercore.shared.observability.logging import get_logger

logger = get_logger("workers.handlers")

#: A handler receives the event and the session bound to the current batch.
Handler = Callable[[OutboxEvent, Session], None]


# --------------------------------------------------------------------- inbox
def already_processed(session: Session, consumer: str, event_id: uuid.UUID) -> bool:
    """True when this consumer has already handled ``event_id``."""
    return (
        session.execute(
            select(InboxEvent.id).where(
                InboxEvent.consumer == consumer, InboxEvent.event_id == event_id
            )
        ).scalar_one_or_none()
        is not None
    )


def mark_processed(
    session: Session,
    *,
    consumer: str,
    event: OutboxEvent,
    processing_ms: int,
    outcome: str = "PROCESSED",
    error: str | None = None,
) -> None:
    """Record the consumer's work, tolerating a concurrent duplicate."""
    try:
        with session.begin_nested():
            session.add(
                InboxEvent(
                    consumer=consumer,
                    event_id=event.id,
                    event_type=event.event_type,
                    organization_id=event.organization_id,
                    payload=event.payload,
                    processed_at=utcnow(),
                    processing_ms=processing_ms,
                    outcome=outcome,
                    error=error[:1000] if error else None,
                )
            )
            session.flush()
    except IntegrityError:
        # Another worker inserted the same (consumer, event_id) first.
        logger.debug("handler.concurrent_duplicate", consumer=consumer, event_id=str(event.id))


def consuming(consumer: str, func: Handler) -> Handler:
    """Wrap ``func`` with inbox deduplication."""

    def handler(event: OutboxEvent, session: Session) -> None:
        if already_processed(session, consumer, event.id):
            logger.debug("handler.skipped_duplicate", consumer=consumer, event_id=str(event.id))
            return
        started = time.perf_counter()
        try:
            func(event, session)
        except Exception as exc:
            mark_processed(
                session,
                consumer=consumer,
                event=event,
                processing_ms=int((time.perf_counter() - started) * 1000),
                outcome="FAILED",
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        mark_processed(
            session,
            consumer=consumer,
            event=event,
            processing_ms=int((time.perf_counter() - started) * 1000),
        )

    handler.__name__ = f"{consumer.replace('.', '_')}_handler"
    return handler


# ------------------------------------------------------------------ handlers
def _log_event(event: OutboxEvent, session: Session) -> None:
    """Emit the event as a structured log line (integration seam)."""
    logger.info(
        "event.consumed",
        event_type=event.event_type,
        aggregate_type=event.aggregate_type,
        aggregate_id=event.aggregate_id,
        organization_id=str(event.organization_id) if event.organization_id else None,
    )


def _risk_followup(event: OutboxEvent, session: Session) -> None:
    """Escalate blocked assessments so operations can act on them."""
    payload = event.payload or {}
    if payload.get("decision") == "BLOCK":
        logger.warning(
            "risk.blocked_transaction",
            assessment_id=payload.get("assessment_id"),
            transaction_id=payload.get("transaction_id"),
            score=payload.get("score"),
            level=payload.get("level"),
        )


def _reconciliation_followup(event: OutboxEvent, session: Session) -> None:
    """Surface reconciliation exceptions that need a human decision."""
    payload = event.payload or {}
    exceptions = int(payload.get("exceptions") or 0)
    if exceptions:
        logger.warning(
            "reconciliation.exceptions_open",
            run_id=payload.get("run_id"),
            exceptions=exceptions,
        )


def _reservation_followup(event: OutboxEvent, session: Session) -> None:
    """Record expired reservations for balance observability."""
    payload = event.payload or {}
    logger.info(
        "reservation.expired",
        reservation_id=payload.get("reservation_id"),
        amount=payload.get("amount"),
    )


# ------------------------------------------------------------------ registry
def _registry() -> dict[str, tuple[str, Handler]]:
    """Map event type -> (consumer name, handler)."""
    return {
        EventType.RISK_ASSESSED.value: ("risk_followup", _risk_followup),
        EventType.RECONCILIATION_EXCEPTION.value: (
            "reconciliation_followup",
            _reconciliation_followup,
        ),
        EventType.RESERVATION_EXPIRED.value: ("reservation_followup", _reservation_followup),
        EventType.TRANSACTION_COMPLETED.value: ("ledger_stream", _log_event),
        EventType.PAYMENT_SETTLED.value: ("ledger_stream", _log_event),
        EventType.TRANSACTION_REVERSED.value: ("ledger_stream", _log_event),
        EventType.PAYMENT_REJECTED.value: ("payment_stream", _log_event),
        EventType.ACCOUNT_CREATED.value: ("account_stream", _log_event),
        EventType.ORGANIZATION_CREATED.value: ("account_stream", _log_event),
    }


def build_handlers(settings: Settings | None = None) -> dict[str, Handler]:
    """Return the handler registry used by :class:`OutboxPublisher`.

    Each entry is already wrapped with inbox deduplication under a stable
    consumer name, so replays are safe.
    """
    handlers: dict[str, Handler] = {}
    for event_type, (consumer, handler_func) in _registry().items():
        handlers[event_type] = consuming(consumer, handler_func)
    return handlers


def handled_event_types() -> list[str]:
    return sorted(_registry())


def inbox_size(session: Session, consumer: str) -> int:
    """Count processed events for one consumer (used by admin endpoints)."""
    return int(
        session.execute(
            select(func.count(InboxEvent.id)).where(InboxEvent.consumer == consumer)
        ).scalar_one()
        or 0
    )


def describe_event(event: OutboxEvent) -> dict[str, Any]:
    return {
        "id": str(event.id),
        "type": event.event_type,
        "aggregate": f"{event.aggregate_type}:{event.aggregate_id}",
        "attempts": event.attempts,
        "status": event.status,
    }
