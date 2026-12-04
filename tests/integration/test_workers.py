"""Tests for the outbox handlers and background workers."""

from __future__ import annotations

import threading
import uuid
from decimal import Decimal

import pytest

from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.workers.handlers import (
    already_processed,
    build_handlers,
    consuming,
    handled_event_types,
    inbox_size,
)

pytestmark = pytest.mark.integration


class TestHandlers:
    def test_registry_covers_key_events(self) -> None:
        handlers = build_handlers()
        assert "risk.assessed" in handlers
        assert "reconciliation.exception" in handlers
        assert "transaction.completed" in handlers
        assert handled_event_types() == sorted(handled_event_types())

    def test_handler_records_inbox_entry(self, tenant, session) -> None:
        event = enqueue_event(
            session,
            event_type=EventType.TRANSACTION_COMPLETED,
            aggregate_type="transaction",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={"transaction_id": "x"},
        )
        session.commit()

        handler = build_handlers()["transaction.completed"]
        handler(event, session)
        session.commit()

        assert already_processed(session, "ledger_stream", event.id) is True
        assert inbox_size(session, "ledger_stream") >= 1

    def test_duplicate_delivery_is_skipped(self, tenant, session) -> None:
        event = enqueue_event(
            session,
            event_type=EventType.TRANSACTION_COMPLETED,
            aggregate_type="transaction",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={},
        )
        session.commit()

        calls = {"count": 0}

        def counting(_event, _session) -> None:
            calls["count"] += 1

        handler = consuming("test_consumer", counting)
        handler(event, session)
        handler(event, session)  # replay
        session.commit()

        assert calls["count"] == 1, "a replayed event must not re-run the side effect"

    def test_failing_handler_records_failure_and_propagates(self, tenant, session) -> None:
        event = enqueue_event(
            session,
            event_type=EventType.RISK_ASSESSED,
            aggregate_type="risk_assessment",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={},
        )
        session.commit()

        def exploding(_event, _session) -> None:
            raise RuntimeError("handler failed")

        handler = consuming("failing_consumer", exploding)
        with pytest.raises(RuntimeError):
            handler(event, session)
        session.commit()

        from sqlalchemy import select

        from ledgercore.shared.events.models import InboxEvent

        row = session.execute(
            select(InboxEvent).where(
                InboxEvent.consumer == "failing_consumer",
                InboxEvent.event_id == event.id,
            )
        ).scalar_one()
        assert row.outcome == "FAILED"
        assert "handler failed" in (row.error or "")


class TestOutboxRelayWithHandlers:
    def test_transfer_event_is_consumed_by_relay(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService
        from ledgercore.shared.events.outbox import OutboxPublisher

        TransactionService(session).create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("25.00"),
            currency="BRL",
        )
        session.commit()

        publisher = OutboxPublisher(session, handlers=build_handlers())
        published = publisher.publish_batch(limit=100)
        session.commit()
        assert published >= 1

        from sqlalchemy import select

        from ledgercore.shared.events.models import InboxEvent

        processed = session.execute(select(InboxEvent)).scalars().all()
        assert processed, "the relay must have written inbox entries"

    def test_replay_does_not_duplicate_side_effects(self, tenant, session) -> None:
        from sqlalchemy import select

        from ledgercore.modules.transactions.service import TransactionService
        from ledgercore.shared.events.models import InboxEvent
        from ledgercore.shared.events.outbox import OutboxPublisher

        TransactionService(session).create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("30.00"),
            currency="BRL",
        )
        session.commit()

        handlers = build_handlers()
        publisher = OutboxPublisher(session, handlers=handlers)
        publisher.publish_batch(limit=100)
        session.commit()
        first_count = len(session.execute(select(InboxEvent)).scalars().all())

        # Simulate at-least-once redelivery of already-published events.
        from ledgercore.shared.events.models import EventStatus, OutboxEvent

        events = session.execute(select(OutboxEvent)).scalars().all()
        for event in events:
            event.status = EventStatus.PENDING.value
        session.commit()
        publisher.publish_batch(limit=100)
        session.commit()

        second_count = len(session.execute(select(InboxEvent)).scalars().all())
        assert second_count == first_count, "redelivery must not re-run handlers"


class TestWorkerClasses:
    def test_outbox_worker_processes_queue(self, tenant, session, test_settings) -> None:
        from ledgercore.workers import OutboxWorker

        enqueue_event(
            session,
            event_type=EventType.ACCOUNT_CREATED,
            aggregate_type="account",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={},
        )
        session.commit()

        worker = OutboxWorker(test_settings, threading.Event())
        processed = worker.run_once(session)
        session.commit()
        assert processed >= 1

    def test_reservation_sweeper_expires_due_holds(self, tenant, session, test_settings) -> None:
        from datetime import timedelta

        from ledgercore.modules.reservations.service import ReservationService
        from ledgercore.workers import ReservationSweeperWorker

        reservation = ReservationService(session, test_settings).create(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("100.00"),
            currency="BRL",
            ttl_seconds=1,
        )
        reservation.expires_at = reservation.expires_at - timedelta(seconds=10)
        session.commit()

        worker = ReservationSweeperWorker(test_settings, threading.Event())
        expired = worker.run_once(session)
        session.commit()
        assert expired == 1

    def test_maintenance_worker_purges_nothing_when_clean(self, session, test_settings) -> None:
        from ledgercore.workers import MaintenanceWorker

        worker = MaintenanceWorker(test_settings, threading.Event())
        assert worker.run_once(session) == 0

    def test_heartbeat_worker_updates_metrics(self, session, test_settings) -> None:
        from ledgercore.shared.observability.metrics import metrics
        from ledgercore.workers import OutboxHeartbeatWorker

        worker = OutboxHeartbeatWorker(test_settings, threading.Event())
        worker.run_once(session)
        # The gauge exists and is readable.
        assert metrics.outbox_backlog._value.get() >= 0

    def test_worker_runtime_snapshot(self, test_settings) -> None:
        from ledgercore.workers import WorkerRuntime

        runtime = WorkerRuntime(test_settings)
        workers = runtime.build()
        names = {w.name for w in workers}
        assert names == {
            "outbox_publisher",
            "reservation_sweeper",
            "maintenance",
            "outbox_heartbeat",
        }

    def test_cli_once_runs_all_workers(self, test_settings) -> None:
        from ledgercore.workers import main

        # --once performs a single deterministic pass and exits.
        assert main(["--once"]) == 0
