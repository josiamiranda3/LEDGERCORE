"""Tests for the transactional outbox, workers and analytics."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest

from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.models import EventStatus
from ledgercore.shared.events.outbox import OutboxPublisher, enqueue_event
from ledgercore.shared.events.types import EventType

pytestmark = pytest.mark.integration


class TestOutboxEnqueue:
    def test_enqueue_persists_pending_event(self, tenant, session) -> None:
        event = enqueue_event(
            session,
            event_type=EventType.TRANSACTION_CREATED,
            aggregate_type="transaction",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={"amount": Decimal("10.00"), "uuid": uuid.uuid4(), "when": utcnow()},
        )
        session.commit()
        assert event.status == EventStatus.PENDING.value
        assert event.attempts == 0
        # Non-JSON-native values must be coerced, never break the insert.
        assert isinstance(event.payload["amount"], str)
        assert isinstance(event.payload["uuid"], str)
        assert isinstance(event.payload["when"], str)

    def test_deduplication_key_is_unique(self, tenant, session) -> None:
        key = f"dedupe-{uuid.uuid4()}"
        enqueue_event(
            session,
            event_type=EventType.PAYMENT_CREATED,
            aggregate_type="payment",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={"a": 1},
            deduplication_key=key,
        )
        session.commit()
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            enqueue_event(
                session,
                event_type=EventType.PAYMENT_CREATED,
                aggregate_type="payment",
                aggregate_id=uuid.uuid4(),
                organization_id=tenant["organization_id"],
                payload={"a": 2},
                deduplication_key=key,
            )
            session.flush()
        session.rollback()

    def test_transaction_emits_outbox_event(self, tenant, session) -> None:
        from sqlalchemy import select

        from ledgercore.modules.transactions.service import TransactionService

        TransactionService(session).create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("10.00"),
            currency="BRL",
        )
        session.commit()
        from ledgercore.shared.events.models import OutboxEvent

        events = session.execute(
            select(OutboxEvent).where(
                OutboxEvent.organization_id == tenant["organization_id"],
                OutboxEvent.event_type == "transaction.completed",
            )
        ).scalars().all()
        assert len(events) >= 1, "a completed transfer must always emit an outbox event"


class TestOutboxPublisher:
    def test_publish_marks_events_published(self, tenant, session) -> None:
        enqueue_event(
            session,
            event_type=EventType.ACCOUNT_CREATED,
            aggregate_type="account",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={"x": 1},
        )
        session.commit()

        handled: list = []

        def record(event, session) -> None:
            handled.append(event.id)

        publisher = OutboxPublisher(session, handlers={"account.created": record})
        published = publisher.publish_batch(limit=10)
        session.commit()
        assert published >= 1
        assert handled

    def test_failing_handler_retries_then_dead_letters(self, tenant, session, test_settings) -> None:
        # Drain whatever the tenant fixture left queued so this test only
        # observes its own event.
        OutboxPublisher(session).publish_batch(limit=1000)
        session.commit()

        event = enqueue_event(
            session,
            event_type=EventType.PAYMENT_SETTLED,
            aggregate_type="payment",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={"x": 1},
        )
        event.max_attempts = 2
        session.commit()

        def always_fails(_event, _session) -> None:
            raise RuntimeError("handler exploded")

        publisher = OutboxPublisher(
            session, handlers={"payment.settled": always_fails}, settings=test_settings
        )
        publisher.publish_batch(limit=5)
        session.commit()
        session.refresh(event)
        assert event.attempts == 1
        assert event.status in (EventStatus.FAILED.value, EventStatus.PENDING.value)
        assert event.last_error is not None

        # Force the retry window so the next attempt is due immediately.
        event.available_at = utcnow() - timedelta(seconds=1)
        session.commit()
        publisher.publish_batch(limit=5)
        session.commit()
        session.refresh(event)
        assert event.status == EventStatus.DEAD_LETTER.value

        from sqlalchemy import select

        from ledgercore.shared.events.models import DeadLetterEvent

        letters = session.execute(
            select(DeadLetterEvent).where(DeadLetterEvent.outbox_event_id == event.id)
        ).scalars().all()
        assert len(letters) == 1

    def test_dead_letter_can_be_replayed(self, tenant, session, test_settings) -> None:
        OutboxPublisher(session).publish_batch(limit=1000)
        session.commit()

        event = enqueue_event(
            session,
            event_type=EventType.RISK_ASSESSED,
            aggregate_type="risk",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={"x": 1},
        )
        event.max_attempts = 1
        session.commit()

        publisher = OutboxPublisher(
            session,
            handlers={"risk.assessed": lambda _e, _s: (_ for _ in ()).throw(RuntimeError("boom"))},
            settings=test_settings,
        )
        publisher.publish_batch(limit=1)
        session.commit()
        session.refresh(event)
        assert event.status == EventStatus.DEAD_LETTER.value

        replayed = publisher.replay_dead_letters([event.id])
        session.commit()
        assert replayed == 1
        session.refresh(event)
        assert event.status == EventStatus.PENDING.value

    def test_backlog_metrics(self, tenant, session) -> None:
        enqueue_event(
            session,
            event_type=EventType.ACCOUNT_CREATED,
            aggregate_type="account",
            aggregate_id=uuid.uuid4(),
            organization_id=tenant["organization_id"],
            payload={},
        )
        session.commit()
        publisher = OutboxPublisher(session)
        count, age = publisher.backlog()
        assert count >= 1
        assert age >= 0

    def test_skip_locked_claim_does_not_duplicate(self, tenant, session) -> None:
        for _ in range(3):
            enqueue_event(
                session,
                event_type=EventType.ACCOUNT_CREATED,
                aggregate_type="account",
                aggregate_id=uuid.uuid4(),
                organization_id=tenant["organization_id"],
                payload={},
            )
        session.commit()
        publisher = OutboxPublisher(session)
        first = publisher.claim_batch(limit=10)
        ids = {e.id for e in first}
        session.commit()
        # Claimed rows are no longer PENDING, so a second claim cannot see them.
        second = publisher.claim_batch(limit=10)
        assert not (ids & {e.id for e in second})


class TestAnalytics:
    def test_transaction_metrics(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.analytics.service import AnalyticsService
        from ledgercore.modules.transactions.service import TransactionService

        transactions = TransactionService(session, test_settings)
        for amount in ("100.00", "200.00"):
            transactions.create_transfer(
                organization_id=tenant["organization_id"],
                source_account_id=tenant["alice"].id,
                destination_account_id=tenant["bob"].id,
                amount=Decimal(amount),
                currency="BRL",
            )
        session.commit()

        metrics = AnalyticsService(session, test_settings).transaction_metrics(
            organization_id=tenant["organization_id"],
            period_start=utcnow() - timedelta(days=1),
            period_end=utcnow() + timedelta(days=1),
            currency="BRL",
        )
        assert metrics.total_transactions >= 4  # 2 seeds + 2 transfers
        assert metrics.completed_transactions >= 2
        assert metrics.total_volume > 0
        assert 0.0 <= metrics.success_rate <= 1.0

    def test_balance_metrics(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.analytics.service import AnalyticsService

        metrics = AnalyticsService(session, test_settings).balance_metrics(
            organization_id=tenant["organization_id"], currency="BRL"
        )
        assert metrics.account_count >= 2
        assert metrics.total_ledger_balance == Decimal("15000.00")
        assert metrics.total_available_balance == Decimal("15000.00")
        assert metrics.by_account_type

    def test_fee_metrics(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.analytics.service import AnalyticsService

        metrics = AnalyticsService(session, test_settings).fee_metrics(
            organization_id=tenant["organization_id"],
            period_start=utcnow() - timedelta(days=1),
            period_end=utcnow() + timedelta(days=1),
            currency="BRL",
        )
        assert metrics.currency == "BRL"
        assert metrics.total_fees >= 0

    def test_daily_series_is_gap_filled(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.analytics.service import AnalyticsService

        series = AnalyticsService(session, test_settings).daily_series(
            organization_id=tenant["organization_id"], currency="BRL", days=7
        )
        assert len(series) == 8
        for point in series:
            assert "date" in point and "count" in point and "volume" in point

    def test_snapshot_can_be_persisted(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.analytics.service import AnalyticsService

        snapshot = AnalyticsService(session, test_settings).save_snapshot(
            organization_id=tenant["organization_id"],
            metric="transaction_volume",
            period_start=utcnow() - timedelta(days=1),
            period_end=utcnow(),
            currency="BRL",
            value_numeric=Decimal("1234.56"),
            value_count=10,
        )
        session.commit()
        assert snapshot.id is not None

    def test_payment_and_reconciliation_metrics(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.analytics.service import AnalyticsService

        service = AnalyticsService(session, test_settings)
        payments = service.payment_metrics(
            organization_id=tenant["organization_id"],
            period_start=utcnow() - timedelta(days=1),
            period_end=utcnow() + timedelta(days=1),
        )
        assert "by_status" in payments and "pending_payments" in payments
        reconciliation = service.reconciliation_metrics(
            organization_id=tenant["organization_id"],
            period_start=utcnow() - timedelta(days=1),
            period_end=utcnow() + timedelta(days=1),
        )
        assert "exceptions" in reconciliation


class TestAdministration:
    def test_health_reports_dependencies(self, session, test_settings) -> None:
        from ledgercore.modules.administration.service import AdministrationService

        health = AdministrationService(session, test_settings).health()
        assert health["status"] in ("ok", "degraded")
        assert "database" in health and "redis" in health

    def test_readiness(self, session, test_settings) -> None:
        from ledgercore.modules.administration.service import AdministrationService

        ok, detail = AdministrationService(session, test_settings).readiness()
        assert ok is True
        assert detail["ready"] is True

    def test_ledger_integrity_report(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.administration.service import AdministrationService

        report = AdministrationService(session, test_settings).ledger_integrity_report(
            tenant["organization_id"]
        )
        assert report["ok"] is True
        assert report["journals_unbalanced"] == 0

    def test_balance_reconciliation_report(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.administration.service import AdministrationService

        report = AdministrationService(session, test_settings).reconciliation_of_balances(
            tenant["organization_id"]
        )
        assert report["consistent"] is True
        assert report["checked_accounts"] >= 2

    def test_operations_snapshot(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.administration.service import AdministrationService

        operations = AdministrationService(session, test_settings).operations(
            tenant["organization_id"]
        )
        assert "outbox" in operations
        assert "workers" in operations
        assert "reservations" in operations

    def test_counts(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.administration.service import AdministrationService

        counts = AdministrationService(session, test_settings).counts()
        assert counts["accounts"] >= 2
        assert counts["journals"] >= 2


class TestOrganizations:
    def test_slug_validation(self, session, test_settings) -> None:
        from ledgercore.modules.organizations.service import OrganizationService
        from ledgercore.shared.exceptions import ValidationError

        with pytest.raises(ValidationError):
            OrganizationService(session, test_settings).create(slug="A", legal_name="X")

    def test_duplicate_slug_conflicts(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.organizations.service import OrganizationService
        from ledgercore.shared.exceptions import ConflictError

        with pytest.raises(ConflictError):
            OrganizationService(session, test_settings).create(
                slug=tenant["organization"].slug, legal_name="Copy"
            )

    def test_membership_lifecycle(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.identity.service import IdentityService
        from ledgercore.modules.organizations.service import OrganizationService

        identity = IdentityService(session, test_settings)
        member = identity.register(
            email=f"member-{uuid.uuid4().hex[:8]}@example.com",
            password="Str0ngPassw0rd!",
            full_name="Member",
        )
        organizations = OrganizationService(session, test_settings)
        membership = organizations.add_member(
            organization_id=tenant["organization_id"], user_id=member.id, role="VIEWER"
        )
        session.flush()
        assert membership.role == "VIEWER"
        assert len(organizations.memberships(tenant["organization_id"])) >= 2

        organizations.remove_member(
            organization_id=tenant["organization_id"], user_id=member.id
        )
        session.flush()
        remaining = [
            m
            for m in organizations.memberships(tenant["organization_id"])
            if m.user_id == member.id
        ]
        assert remaining[0].is_active is False

    def test_last_owner_cannot_be_removed(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.organizations.service import OrganizationService
        from ledgercore.shared.exceptions import ConflictError

        with pytest.raises(ConflictError, match="last owner"):
            OrganizationService(session, test_settings).remove_member(
                organization_id=tenant["organization_id"], user_id=tenant["user"].id
            )

    def test_list_organizations_for_user(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.organizations.service import OrganizationService

        organizations = OrganizationService(session, test_settings).list_for_user(
            tenant["user"].id
        )
        assert any(org.id == tenant["organization_id"] for org in organizations)

    def test_status_transition(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.organizations.models import OrganizationStatus
        from ledgercore.modules.organizations.service import OrganizationService

        organization = OrganizationService(session, test_settings).update_status(
            organization_id=tenant["organization_id"],
            status=OrganizationStatus.SUSPENDED,
            reason="compliance review",
        )
        session.flush()
        assert organization.status == "SUSPENDED"


class TestAuditAndRiskRules:
    def test_seed_risk_rules_per_tenant(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.risk.service import RiskService

        service = RiskService(session, test_settings)
        rules = service.active_rules(tenant["organization_id"])
        assert len(rules) >= 8
        codes = {rule.code for rule in rules}
        assert "VELOCITY_TX_COUNT" in codes
        assert "BALANCE_DRAIN" in codes

    def test_identity_roles_are_seeded(self, session, test_settings) -> None:
        from ledgercore.modules.identity.service import IdentityService

        roles = IdentityService(session, test_settings).ensure_roles()
        assert set(roles) == {"OWNER", "ADMIN", "OPERATOR", "ANALYST", "AUDITOR", "VIEWER"}
