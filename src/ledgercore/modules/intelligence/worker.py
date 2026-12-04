"""AI worker: consumes core domain events and produces intelligence.

Critical guarantee (ADR-013): **this worker is not on the money path.** If it is
stopped, slow, or crashing, transactions still complete because the outbox write
happens inside the business transaction and the relay is a separate consumer.

Processing is idempotent through the existing ``inbox_events`` mechanism: a
redelivered event does not produce a second prediction or alert.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.intelligence.adapters import build_reader
from ledgercore.modules.intelligence.models import AIToolExecution  # noqa: F401  (schema import)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.models import InboxEvent, OutboxEvent
from ledgercore.shared.events.types import EventType
from ledgercore.shared.observability.logging import get_logger
from ledgercore.shared.observability.metrics import metrics
from ledgercore.workers import BaseWorker

logger = get_logger("intelligence.worker")

#: Events the AI layer reacts to. Anything else is ignored (and acknowledged).
HANDLED_EVENTS: frozenset[str] = frozenset(
    {
        EventType.TRANSACTION_COMPLETED.value,
        EventType.TRANSACTION_CREATED.value,
        EventType.PAYMENT_SETTLED.value,
        EventType.RECONCILIATION_EXCEPTION.value,
        EventType.RECONCILIATION_COMPLETED.value,
    }
)

CONSUMER = "financial_intelligence"


class IntelligenceWorker(BaseWorker):
    """Scores completed transactions and refreshes behavioural profiles."""

    name = "ai_intelligence"

    def __init__(self, settings: Settings, stop_event: threading.Event) -> None:
        super().__init__(settings, stop_event)
        self.settings = settings
        self._last_maintenance: datetime | None = None

    @property
    def interval_seconds(self) -> float:
        return self.settings.ai_worker_poll_interval_seconds

    # ------------------------------------------------------------------ work
    def run_once(self, session: Session) -> int:
        if not self.settings.ai_enabled:
            return 0

        processed = self._process_events(session)
        self._maybe_run_maintenance(session)
        self._refresh_queue_gauge(session)
        return processed

    def _process_events(self, session: Session) -> int:
        events = self._claim_events(session)
        if not events:
            return 0

        processed = 0
        for event in events:
            try:
                handled = self._handle_event(session, event)
                self._mark_processed(session, event, handled)
                processed += 1
                metrics.ai_worker_processed_total.labels(outcome="ok").inc()
            except Exception as exc:
                session.rollback()
                logger.warning(
                    "intelligence.event_failed",
                    event_type=event.event_type,
                    error=str(exc)[:200],
                )
                metrics.ai_worker_processed_total.labels(outcome="error").inc()
                self._mark_failed(session, event, exc)
        return processed

    def _maybe_run_maintenance(self, session: Session) -> None:
        """Run retention at most once per configured interval.

        Scheduled inside the existing worker loop rather than through a new
        scheduler: the runtime already provides an interval tick, idempotent
        execution and graceful shutdown. Retention is a no-op unless
        ``ai_retention_enabled`` is true.
        """
        if not self.settings.ai_retention_enabled:
            return
        now = utcnow()
        interval = timedelta(hours=self.settings.ai_retention_interval_hours)
        if self._last_maintenance is not None and (now - self._last_maintenance) < interval:
            return
        from ledgercore.modules.intelligence.maintenance import RetentionService

        try:
            outcome = RetentionService(session, self.settings).run(dry_run=False)
            session.commit()
            logger.info(
                "intelligence.retention_ran",
                deleted=outcome.total_deleted,
                errors=len(outcome.errors),
            )
        except Exception as exc:
            session.rollback()
            logger.warning("intelligence.retention_error", error=str(exc)[:200])
        self._last_maintenance = now

    def _claim_events(self, session: Session) -> list[OutboxEvent]:
        """Claim unpublished AI-relevant events with SKIP LOCKED."""
        stmt = (
            select(OutboxEvent)
            .where(
                OutboxEvent.event_type.in_(HANDLED_EVENTS),
                OutboxEvent.status.in_(("PENDING", "FAILED")),
                OutboxEvent.available_at <= utcnow(),
            )
            .order_by(OutboxEvent.created_at)
            .limit(self.settings.ai_worker_batch_size)
            .with_for_update(skip_locked=True)
        )
        return list(session.execute(stmt).scalars())

    def _handle_event(self, session: Session, event: OutboxEvent) -> bool:
        if event.event_type in (
            EventType.TRANSACTION_COMPLETED.value,
            EventType.TRANSACTION_CREATED.value,
        ):
            return self._score_transaction_event(session, event)
        if event.event_type == EventType.PAYMENT_SETTLED.value:
            return self._score_payment_event(session, event)
        if event.event_type in (
            EventType.RECONCILIATION_EXCEPTION.value,
            EventType.RECONCILIATION_COMPLETED.value,
        ):
            return self._suggest_reconciliation(session, event)
        return False

    def _score_transaction_event(self, session: Session, event: OutboxEvent) -> bool:
        from ledgercore.modules.intelligence.fraud.service import FraudScoringService

        payload = event.payload or {}
        organization_id = _as_uuid(payload.get("organization_id")) or event.organization_id
        transaction_id = _as_uuid(payload.get("transaction_id"))
        if organization_id is None or transaction_id is None:
            return False

        reader = build_reader(session)
        transaction = reader.transaction_by_id(organization_id, transaction_id)
        if transaction is None:
            # The row may not be visible yet, or was removed: acknowledge quietly.
            return False
        if transaction.status not in ("COMPLETED", "PARTIALLY_REVERSED"):
            return False

        FraudScoringService(session, self.settings).score_transaction(
            organization_id=organization_id,
            reader=reader,
            transaction=transaction,
            correlation_id=event.correlation_id,
            explain=self.settings.ai_explainability_enabled,
        )
        return True

    def _score_payment_event(self, session: Session, event: OutboxEvent) -> bool:
        """Payments are scored through their linked transaction when available."""
        from ledgercore.modules.intelligence.fraud.service import FraudScoringService

        payload = event.payload or {}
        organization_id = event.organization_id
        transaction_id = _as_uuid(payload.get("transaction_id"))
        if organization_id is None or transaction_id is None:
            return False
        reader = build_reader(session)
        transaction = reader.transaction_by_id(organization_id, transaction_id)
        if transaction is None:
            return False
        FraudScoringService(session, self.settings).score_transaction(
            organization_id=organization_id,
            reader=reader,
            transaction=transaction,
            correlation_id=event.correlation_id,
            explain=False,
        )
        return True

    def _suggest_reconciliation(self, session: Session, event: OutboxEvent) -> bool:
        """Generate candidate matches for exceptions raised by a run."""
        if not self.settings.ai_reconciliation_enabled:
            return False
        from ledgercore.modules.intelligence.reconciliation.matcher import (
            IntelligentReconciliationService,
        )
        from ledgercore.modules.reconciliation.models import ReconciliationItem

        payload = event.payload or {}
        run_id = _as_uuid(payload.get("run_id"))
        organization_id = event.organization_id or _as_uuid(payload.get("organization_id"))
        if run_id is None or organization_id is None:
            return False

        items = list(
            session.execute(
                select(ReconciliationItem)
                .where(
                    ReconciliationItem.run_id == run_id,
                    ReconciliationItem.status.in_(("MISSING_INTERNAL", "UNDER_REVIEW")),
                )
                .limit(25)
            ).scalars()
        )
        if not items:
            return False

        from ledgercore.modules.intelligence.contracts import ReconciliationItemProjection

        reader = build_reader(session)
        service = IntelligentReconciliationService(session, self.settings)
        for item in items:
            service.suggest_for_item(
                organization_id=organization_id,
                reader=reader,
                item=ReconciliationItemProjection(
                    item_id=item.id,
                    run_id=item.run_id,
                    organization_id=item.organization_id,
                    status=item.status,
                    external_reference=item.external_reference,
                    internal_reference=item.internal_reference,
                    external_amount=item.external_amount,
                    internal_amount=item.internal_amount,
                    external_currency=item.external_currency,
                    internal_currency=item.internal_currency,
                    external_occurred_at=item.external_occurred_at,
                    internal_occurred_at=item.internal_occurred_at,
                    payment_id=item.payment_id,
                    raw_external=item.raw_external,
                ),
            )
        return True

    # ------------------------------------------------------------ idempotency
    def _already_processed(self, session: Session, event: OutboxEvent) -> bool:
        return (
            session.execute(
                select(InboxEvent.id).where(
                    InboxEvent.consumer == CONSUMER, InboxEvent.event_id == event.id
                )
            ).scalar_one_or_none()
            is not None
        )

    def _mark_processed(self, session: Session, event: OutboxEvent, handled: bool) -> None:
        if event.status != "PUBLISHED":
            event.status = "PUBLISHED"
            event.published_at = utcnow()
            event.attempts += 1
        event.last_error = None
        if not self._already_processed(session, event):
            session.add(
                InboxEvent(
                    consumer=CONSUMER,
                    event_id=event.id,
                    event_type=event.event_type,
                    organization_id=event.organization_id,
                    payload={"handled": handled},
                    processed_at=utcnow(),
                    outcome="PROCESSED" if handled else "IGNORED",
                )
            )
        session.flush()

    def _mark_failed(self, session: Session, event: OutboxEvent, exc: Exception) -> None:
        """Leave the event retryable with a bounded attempt counter."""
        event.attempts += 1
        event.last_error = f"{type(exc).__name__}: {exc}"[:1000]
        if event.attempts >= self.settings.ai_worker_max_attempts:
            event.status = "DEAD_LETTER"
            logger.error(
                "intelligence.event_dead_lettered",
                event_type=event.event_type,
                event_id=str(event.id),
            )
        else:
            event.status = "FAILED"
            event.available_at = utcnow()
        session.flush()

    def _refresh_queue_gauge(self, session: Session) -> None:
        from sqlalchemy import func

        depth = session.execute(
            select(func.count(OutboxEvent.id)).where(
                OutboxEvent.event_type.in_(HANDLED_EVENTS),
                OutboxEvent.status.in_(("PENDING", "FAILED")),
            )
        ).scalar_one()
        metrics.ai_worker_queue_depth.set(int(depth or 0))


def _as_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str):
        try:
            return uuid.UUID(value)
        except ValueError:
            return None
    return None


def build_intelligence_worker(
    settings: Settings | None = None, stop_event: threading.Event | None = None
) -> IntelligenceWorker:
    settings = settings or get_settings()
    return IntelligenceWorker(settings, stop_event or threading.Event())


__all__ = [
    "CONSUMER",
    "HANDLED_EVENTS",
    "IntelligenceWorker",
    "build_intelligence_worker",
]
