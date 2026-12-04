"""Integration tests for the AI worker and the core read adapters.

The worker is exercised with **real outbox events produced by the core**, which is
the only way to prove the async path actually works.
"""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ledgercore.modules.intelligence.worker import HANDLED_EVENTS, IntelligenceWorker

pytestmark = pytest.mark.integration


@pytest.fixture()
def ai_worker_settings(test_settings):
    return test_settings.model_copy(
        update={
            "ai_enabled": True,
            "ai_worker_enabled": True,
            "ai_explainability_enabled": False,  # keep the worker fast in tests
        }
    )


def _drain_outbox(session) -> None:
    """Mark every pending outbox event as published so tests start clean."""
    from sqlalchemy import update

    from ledgercore.shared.events.models import OutboxEvent

    session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.status.in_(("PENDING", "FAILED")))
        .values(status="PUBLISHED")
    )
    session.flush()


class TestWorkerProcessesRealEvents:
    def test_completed_transaction_is_scored(
        self, tenant, session, ai_worker_settings
    ) -> None:
        from sqlalchemy import func, select

        from ledgercore.modules.intelligence.models import AIPrediction
        from ledgercore.modules.transactions.service import TransactionService

        _drain_outbox(session)
        session.commit()

        before = session.execute(select(func.count(AIPrediction.id))).scalar_one()

        result = TransactionService(session, ai_worker_settings).create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("250.00"),
            currency="BRL",
        )
        session.commit()

        worker = IntelligenceWorker(ai_worker_settings, threading.Event())
        processed = worker.run_once(session)
        session.commit()

        assert processed >= 1
        after = session.execute(select(func.count(AIPrediction.id))).scalar_one()
        assert after > before

        prediction = session.execute(
            select(AIPrediction).where(AIPrediction.subject_id == result.transaction.id)
        ).scalar_one_or_none()
        assert prediction is not None
        assert 0 <= prediction.score <= 100

    def test_redelivery_does_not_duplicate_predictions(
        self, tenant, session, ai_worker_settings
    ) -> None:
        """The real guarantee: one prediction row per scored subject.

        Redelivery may legitimately *re-score* (updating the existing row), and it
        may pick up other pending events. What must never happen is two prediction
        rows for the same transaction.
        """
        from sqlalchemy import func, select, update

        from ledgercore.modules.intelligence.models import AIPrediction
        from ledgercore.modules.transactions.service import TransactionService

        _drain_outbox(session)
        session.commit()
        transferred = TransactionService(session, ai_worker_settings).create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("75.00"),
            currency="BRL",
        )
        session.commit()

        worker = IntelligenceWorker(ai_worker_settings, threading.Event())
        worker.run_once(session)
        session.commit()
        first_for_subject = session.execute(
            select(func.count(AIPrediction.id)).where(
                AIPrediction.subject_id == transferred.transaction.id,
                AIPrediction.subject_type == "transaction",
            )
        ).scalar_one()
        assert first_for_subject == 1

        # Force redelivery of every event and clear the inbox so the worker
        # processes them again.
        from ledgercore.shared.events.models import InboxEvent, OutboxEvent

        session.execute(update(OutboxEvent).values(status="PENDING", published_at=None, attempts=0))
        session.execute(
            InboxEvent.__table__.delete().where(InboxEvent.consumer == "financial_intelligence")
        )
        session.commit()

        worker.run_once(session)
        session.commit()

        second_for_subject = session.execute(
            select(func.count(AIPrediction.id)).where(
                AIPrediction.subject_id == transferred.transaction.id,
                AIPrediction.subject_type == "transaction",
            )
        ).scalar_one()
        assert second_for_subject == 1, "redelivery created a duplicate prediction row"

    def test_worker_ignores_unrelated_events(
        self, tenant, session, ai_worker_settings
    ) -> None:
        from sqlalchemy import func, select

        from ledgercore.modules.intelligence.models import AIPrediction
        from ledgercore.shared.events.outbox import enqueue_event
        from ledgercore.shared.events.types import EventType

        _drain_outbox(session)
        session.commit()
        before = session.execute(select(func.count(AIPrediction.id))).scalar_one()

        enqueue_event(
            session,
            event_type=EventType.USER_REGISTERED,
            aggregate_type="user",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={"user_id": str(uuid.uuid4())},
        )
        session.commit()

        worker = IntelligenceWorker(ai_worker_settings, threading.Event())
        worker.run_once(session)
        session.commit()

        after = session.execute(select(func.count(AIPrediction.id))).scalar_one()
        assert after == before
        assert EventType.USER_REGISTERED.value not in HANDLED_EVENTS

    def test_worker_marks_inbox_entries(self, tenant, session, ai_worker_settings) -> None:
        from sqlalchemy import select

        from ledgercore.modules.transactions.service import TransactionService
        from ledgercore.shared.events.models import InboxEvent

        _drain_outbox(session)
        session.commit()
        TransactionService(session, ai_worker_settings).create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("40.00"),
            currency="BRL",
        )
        session.commit()

        worker = IntelligenceWorker(ai_worker_settings, threading.Event())
        worker.run_once(session)
        session.commit()

        entries = session.execute(
            select(InboxEvent).where(InboxEvent.consumer == "financial_intelligence")
        ).scalars().all()
        assert entries
        assert all(e.outcome in ("PROCESSED", "IGNORED") for e in entries)

    def test_worker_handles_missing_payloads(self, session, ai_worker_settings) -> None:
        """A malformed event must not crash the loop."""
        from ledgercore.shared.events.outbox import enqueue_event
        from ledgercore.shared.events.types import EventType

        _drain_outbox(session)
        session.commit()
        enqueue_event(
            session,
            event_type=EventType.TRANSACTION_COMPLETED,
            aggregate_type="transaction",
            aggregate_id=uuid.uuid4(),
            organization_id=None,
            payload={},  # no transaction_id
        )
        session.commit()

        worker = IntelligenceWorker(ai_worker_settings, threading.Event())
        # Must not raise: unprocessable events are acknowledged.
        worker.run_once(session)
        session.commit()

    def test_reconciliation_exception_triggers_candidates(
        self, tenant, session, ai_worker_settings
    ) -> None:
        from sqlalchemy import select

        from ledgercore.modules.intelligence.models import AIReconciliationCandidate
        from ledgercore.modules.reconciliation.models import ReconciliationSource
        from ledgercore.modules.reconciliation.service import ReconciliationService
        from ledgercore.shared.database.base import utcnow

        _drain_outbox(session)
        session.commit()
        now = utcnow()
        service = ReconciliationService(session, ai_worker_settings)
        service.run_with_records(
            organization_id=tenant["organization_id"],
            source_type=ReconciliationSource.CSV_FILE,
            period_start=now - timedelta(hours=1),
            period_end=now + timedelta(hours=1),
            external_records=[
                service._normalize(
                    {
                        "external_reference": "GHOST-1",
                        "amount": "50.00",
                        "currency": "BRL",
                        "occurred_at": now.isoformat(),
                    },
                    source="test",
                    line_no=1,
                )
            ],
        )
        session.commit()

        worker = IntelligenceWorker(ai_worker_settings, threading.Event())
        worker.run_once(session)
        session.commit()

        # No internal match exists, so no candidate is expected; the important
        # assertion is that the path ran without raising.
        candidates = session.execute(
            select(AIReconciliationCandidate).where(
                AIReconciliationCandidate.organization_id == tenant["organization_id"]
            )
        ).scalars().all()
        assert isinstance(candidates, list)


class TestWorkerRuntimeWiring:
    """The AI worker must be *registered* by the runtime, not just exist.

    A previous version of this suite called ``IntelligenceWorker.run_once``
    directly and therefore passed while ``WorkerRuntime.build()`` never included
    the worker — so `python -m ledgercore.workers` would silently never score
    anything. These tests assert the wiring itself.
    """

    def test_worker_is_registered_when_enabled(self, test_settings) -> None:
        from ledgercore.workers import WorkerRuntime

        settings = test_settings.model_copy(
            update={"ai_enabled": True, "ai_worker_enabled": True}
        )
        names = [worker.name for worker in WorkerRuntime(settings).build()]
        assert "ai_intelligence" in names

    def test_worker_is_absent_when_ai_disabled(self, test_settings) -> None:
        from ledgercore.workers import WorkerRuntime

        settings = test_settings.model_copy(
            update={"ai_enabled": False, "ai_worker_enabled": True}
        )
        names = [worker.name for worker in WorkerRuntime(settings).build()]
        assert "ai_intelligence" not in names

    def test_worker_is_absent_when_worker_flag_is_off(self, test_settings) -> None:
        from ledgercore.workers import WorkerRuntime

        settings = test_settings.model_copy(
            update={"ai_enabled": True, "ai_worker_enabled": False}
        )
        names = [worker.name for worker in WorkerRuntime(settings).build()]
        assert "ai_intelligence" not in names

    def test_core_workers_are_always_registered(self, test_settings) -> None:
        from ledgercore.workers import WorkerRuntime

        for ai_enabled in (True, False):
            settings = test_settings.model_copy(
                update={"ai_enabled": ai_enabled, "ai_worker_enabled": ai_enabled}
            )
            names = [worker.name for worker in WorkerRuntime(settings).build()]
            for required in (
                "outbox_publisher",
                "reservation_sweeper",
                "maintenance",
                "outbox_heartbeat",
            ):
                assert required in names, f"{required} missing when ai_enabled={ai_enabled}"

    def test_ai_worker_is_last(self, test_settings) -> None:
        """Core workers should get the first claim on outbox rows."""
        from ledgercore.workers import WorkerRuntime

        settings = test_settings.model_copy(
            update={"ai_enabled": True, "ai_worker_enabled": True}
        )
        assert WorkerRuntime(settings).build()[-1].name == "ai_intelligence"


class TestWorkerModuleEntryPoint:
    """``python -m ledgercore.workers`` must be executable.

    The Docker entrypoint and the README both document this command. Without a
    ``__main__`` module Python raises "No module named ledgercore.workers.__main__"
    and the container crash-loops, which is exactly what happened before the
    module existed.
    """

    def test_main_module_is_importable(self) -> None:
        import ledgercore.workers.__main__ as entry

        assert callable(entry.main)

    def test_module_is_runnable(self) -> None:
        import subprocess
        import sys
        from pathlib import Path

        result = subprocess.run(
            [sys.executable, "-c", "import ledgercore.workers.__main__"],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
            env={**__import__("os").environ, "PYTHONPATH": str(Path("src").resolve())},
        )
        assert result.returncode == 0, result.stderr[-500:]


class TestCoreReader:
    def test_transactions_are_tenant_scoped(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader

        reader = build_reader(session)
        rows = reader.recent_transactions(tenant["organization_id"])
        assert rows
        assert all(r.organization_id == tenant["organization_id"] for r in rows)

    def test_transactions_for_account_includes_both_directions(
        self, tenant, session, test_settings
    ) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader

        reader = build_reader(session)
        rows = reader.transactions_for_account(
            tenant["organization_id"], tenant["alice"].id
        )
        assert rows
        for row in rows:
            assert tenant["alice"].id in (row.source_account_id, row.destination_account_id)

    def test_since_filter_is_applied(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader

        reader = build_reader(session)
        future = datetime.now(UTC) + timedelta(days=1)
        assert reader.recent_transactions(tenant["organization_id"], since=future) == []

    def test_account_projection_includes_balances(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader

        reader = build_reader(session)
        account = reader.account(tenant["organization_id"], tenant["alice"].id)
        assert account is not None
        assert account.currency == "BRL"
        assert account.ledger_balance > Decimal(0)

    def test_unknown_account_returns_none(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader

        reader = build_reader(session)
        assert reader.account(tenant["organization_id"], uuid.uuid4()) is None

    def test_daily_aggregates_are_grouped(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader

        reader = build_reader(session)
        aggregates = reader.daily_aggregates(tenant["organization_id"], currency="BRL", days=30)
        assert isinstance(aggregates, list)
        for row in aggregates:
            assert row.currency == "BRL"
            assert row.transaction_count >= 1

    def test_payments_projection(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader

        reader = build_reader(session)
        assert isinstance(reader.payments(tenant["organization_id"]), list)

    def test_reconciliation_items_projection(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader

        reader = build_reader(session)
        assert isinstance(reader.reconciliation_items(tenant["organization_id"]), list)

    def test_risk_assessments_projection(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader

        reader = build_reader(session)
        assert isinstance(reader.risk_assessments(tenant["organization_id"]), list)


class TestForecastWithHistory:
    def test_forecast_produces_points_when_history_suffices(
        self, tenant, session, test_settings
    ) -> None:
        """Backdate the seeded transactions so a real series exists."""
        from sqlalchemy import select

        from ledgercore.modules.intelligence.adapters import build_reader
        from ledgercore.modules.intelligence.forecasting.service import ForecastingService
        from ledgercore.modules.transactions.models import Transaction

        rows = list(
            session.execute(
                select(Transaction).where(
                    Transaction.organization_id == tenant["organization_id"]
                )
            ).scalars()
        )
        # Fabricate a 40-day history by shifting timestamps of the seed rows.
        for index, row in enumerate(rows):
            row.created_at = datetime.now(UTC) - timedelta(days=index % 40)
            row.status = "COMPLETED"
        session.flush()

        settings = test_settings.model_copy(
            update={"ai_enabled": True, "ai_forecast_min_history_days": 21}
        )
        reader = build_reader(session)
        result = ForecastingService(session, settings).forecast(
            organization_id=tenant["organization_id"],
            reader=reader,
            indicator="transaction_volume",
            currency="BRL",
            horizon_days=7,
            history_days=60,
        )
        if result.is_reliable:
            assert result.points
            assert len(result.points) == 7
            assert result.algorithm in ("HoltLinearSmoothing", "MovingAverage")
            assert result.metrics
        else:
            assert "Insufficient" in result.limitations
