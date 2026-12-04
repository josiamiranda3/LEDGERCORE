"""Tests for AI retention and scheduled maintenance.

The decisive property is not "it deletes old rows" but **"it can only ever delete
AI-owned rows"**. The financial core must be structurally unreachable.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from ledgercore.modules.intelligence.maintenance import (
    PROTECTED_TABLES,
    RETENTION_RULES,
    RetentionService,
)

pytestmark = pytest.mark.integration


class TestRetentionPolicy:
    """Static invariants: the policy itself must be safe before it runs."""

    def test_no_protected_table_is_eligible(self) -> None:
        eligible = {rule.table for rule in RETENTION_RULES}
        overlap = eligible & PROTECTED_TABLES
        assert not overlap, f"retention may touch financial tables: {overlap}"

    def test_every_eligible_table_is_ai_owned(self) -> None:
        for rule in RETENTION_RULES:
            assert rule.table.startswith("ai_"), rule.table

    def test_governance_records_are_permanent(self) -> None:
        permanent = {rule.table for rule in RETENTION_RULES if rule.keep_days is None}
        assert "ai_model_versions" in permanent
        assert "ai_models" in permanent
        assert "ai_dataset_versions" in permanent

    def test_every_rule_is_documented(self) -> None:
        for rule in RETENTION_RULES:
            assert rule.rationale
            assert rule.column
            if rule.keep_days is not None:
                assert rule.keep_days > 0

    def test_no_wildcard_or_unbounded_table_reference(self) -> None:
        for rule in RETENTION_RULES:
            assert "*" not in rule.table
            assert rule.table.islower()

    def test_policy_covers_the_expected_tables(self) -> None:
        covered = {rule.table for rule in RETENTION_RULES}
        for expected in (
            "ai_predictions",
            "ai_explanations",
            "ai_risk_alerts",
            "ai_messages",
            "ai_conversations",
            "ai_tool_executions",
            "ai_drift_events",
            "ai_dataset_versions",
        ):
            assert expected in covered, expected


class TestRetentionDryRun:
    def test_dry_run_matches_without_deleting(self, session, test_settings) -> None:
        from sqlalchemy import func, select

        from ledgercore.modules.intelligence.models import AIRiskAlert

        before = int(session.execute(select(func.count(AIRiskAlert.id))).scalar_one())
        outcome = RetentionService(session, test_settings).dry_run()
        after = int(session.execute(select(func.count(AIRiskAlert.id))).scalar_one())

        assert outcome.dry_run is True
        assert outcome.total_deleted == 0
        assert after == before, "a dry run deleted rows"
        assert isinstance(outcome.as_dict()["per_table"], dict)

    def test_dry_run_reports_cutoffs(self, session, test_settings) -> None:
        outcome = RetentionService(session, test_settings).dry_run()
        for table, entry in outcome.per_table.items():
            assert "cutoff" in entry, table
            assert "keep_days" in entry, table
            assert "matched" in entry, table

    def test_status_returns_row_counts(self, session, test_settings) -> None:
        status = RetentionService(session, test_settings).status()
        assert "tables" in status
        assert "ai_predictions" in status["tables"]
        assert status["tables"]["ai_predictions"]["rows"] >= 0


class TestRetentionApply:
    def _make_expired_alert(self, session, tenant, *, days_old: int) -> uuid.UUID:
        from ledgercore.modules.intelligence.models import AIRiskAlert

        alert = AIRiskAlert(
            organization_id=tenant["organization_id"],
            subject_type="transaction",
            subject_id=uuid.uuid4(),
            severity="LOW",
            status="OPEN",
            title=f"retention-test-{uuid.uuid4().hex[:8]}",
            summary="created by a retention test",
            score=10,
            policy_code="test",
            policy_version=1,
            occurred_at=datetime.now(UTC) - timedelta(days=days_old),
        )
        session.add(alert)
        session.flush()
        return alert.id

    def test_disabled_retention_deletes_nothing(self, session, tenant, test_settings) -> None:

        from ledgercore.modules.intelligence.models import AIRiskAlert

        alert_id = self._make_expired_alert(session, tenant, days_old=400)
        settings = test_settings.model_copy(update={"ai_retention_enabled": False})
        outcome = RetentionService(session, settings).apply()
        session.commit()

        still_there = session.get(AIRiskAlert, alert_id)
        assert still_there is not None, "retention ran while disabled"
        assert "ai_retention_enabled=false" in outcome.skipped

    def test_enabled_retention_deletes_only_expired_rows(
        self, session, tenant, test_settings
    ) -> None:

        from ledgercore.modules.intelligence.models import AIRiskAlert

        expired_id = self._make_expired_alert(session, tenant, days_old=400)
        recent_id = self._make_expired_alert(session, tenant, days_old=1)

        settings = test_settings.model_copy(
            update={"ai_retention_enabled": True, "ai_retention_batch_size": 100}
        )
        RetentionService(session, settings).apply()
        session.commit()

        assert session.get(AIRiskAlert, expired_id) is None, "expired row survived"
        assert session.get(AIRiskAlert, recent_id) is not None, "recent row was deleted"

    def test_retention_is_idempotent(self, session, tenant, test_settings) -> None:
        self._make_expired_alert(session, tenant, days_old=400)
        settings = test_settings.model_copy(update={"ai_retention_enabled": True})
        service = RetentionService(session, settings)
        first = service.apply()
        second = service.apply()
        assert first.total_deleted >= second.total_deleted
        assert all(entry.get("deleted", 0) == 0 for entry in second.per_table.values())

    def test_retention_respects_the_batch_size(self, session, tenant, test_settings) -> None:
        for _ in range(3):
            self._make_expired_alert(session, tenant, days_old=400)
        settings = test_settings.model_copy(
            update={"ai_retention_enabled": True, "ai_retention_batch_size": 1}
        )
        outcome = RetentionService(session, settings).apply()
        session.commit()
        alerts = outcome.per_table.get("ai_risk_alerts", {})
        assert alerts.get("deleted", 0) <= 1, "batch size was not respected"
        assert alerts.get("remaining", 0) >= 2, "remaining count should be reported"

    def test_financial_tables_are_untouched(self, tenant, session, test_settings) -> None:
        """The decisive test: a full retention pass changes no financial row."""
        from sqlalchemy import func, select

        from ledgercore.modules.balances.models import CustomerBalance
        from ledgercore.modules.ledger.models import Journal, JournalEntry
        from ledgercore.modules.transactions.models import Transaction

        before = {
            "transactions": int(session.execute(select(func.count(Transaction.id))).scalar_one()),
            "journals": int(session.execute(select(func.count(Journal.id))).scalar_one()),
            "journal_entries": int(
                session.execute(select(func.count(JournalEntry.id))).scalar_one()
            ),
            "balances": int(
                session.execute(select(func.count(CustomerBalance.account_id))).scalar_one()
            ),
        }

        self._make_expired_alert(session, tenant, days_old=400)
        settings = test_settings.model_copy(update={"ai_retention_enabled": True})
        RetentionService(session, settings).apply()
        session.commit()

        after = {
            "transactions": int(session.execute(select(func.count(Transaction.id))).scalar_one()),
            "journals": int(session.execute(select(func.count(Journal.id))).scalar_one()),
            "journal_entries": int(
                session.execute(select(func.count(JournalEntry.id))).scalar_one()
            ),
            "balances": int(
                session.execute(select(func.count(CustomerBalance.account_id))).scalar_one()
            ),
        }
        assert before == after, f"retention modified financial tables: {before} -> {after}"

    def test_retention_tolerates_a_missing_model(self, session, test_settings) -> None:
        service = RetentionService(session, test_settings)
        assert service._model_for("not_a_real_table") is None


class TestScheduledMaintenance:
    def test_worker_skips_maintenance_when_disabled(self, session, test_settings) -> None:
        import threading

        from ledgercore.modules.intelligence.worker import IntelligenceWorker

        settings = test_settings.model_copy(
            update={
                "ai_enabled": True,
                "ai_worker_enabled": True,
                "ai_retention_enabled": False,
            }
        )
        worker = IntelligenceWorker(settings, threading.Event())
        worker.run_once(session)
        assert worker._last_maintenance is None

    def test_worker_runs_maintenance_once_per_interval(self, session, test_settings) -> None:
        import threading

        from ledgercore.modules.intelligence.worker import IntelligenceWorker

        settings = test_settings.model_copy(
            update={
                "ai_enabled": True,
                "ai_worker_enabled": True,
                "ai_retention_enabled": True,
                "ai_retention_interval_hours": 24,
            }
        )
        worker = IntelligenceWorker(settings, threading.Event())
        worker.run_once(session)
        first = worker._last_maintenance
        assert first is not None, "maintenance should have run"

        worker.run_once(session)
        assert worker._last_maintenance == first, "maintenance ran twice within the interval"

    def test_maintenance_does_not_block_event_processing(
        self, tenant, session, test_settings
    ) -> None:
        import threading
        from decimal import Decimal as _D

        from sqlalchemy import update

        from ledgercore.modules.intelligence.worker import IntelligenceWorker
        from ledgercore.modules.transactions.service import TransactionService
        from ledgercore.shared.events.models import OutboxEvent

        session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.status.in_(("PENDING", "FAILED")))
            .values(status="PUBLISHED")
        )
        session.commit()

        TransactionService(session, test_settings).create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=_D("10.00"),
            currency="BRL",
        )
        session.commit()

        settings = test_settings.model_copy(
            update={
                "ai_enabled": True,
                "ai_worker_enabled": True,
                "ai_retention_enabled": True,
            }
        )
        worker = IntelligenceWorker(settings, threading.Event())
        processed = worker.run_once(session)
        session.commit()
        assert processed >= 1, "events were not processed alongside maintenance"
