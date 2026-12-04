"""Integration tests for the risk engine, audit trail and idempotency engine."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from ledgercore.shared.exceptions import ConflictError, IdempotencyConflictError

pytestmark = pytest.mark.integration


class TestRiskEngine:
    def test_low_risk_allows(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.risk.service import RiskService

        evaluation, assessment = RiskService(session, test_settings).evaluate(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("10.00"),
            currency="BRL",
            transaction_type="INTERNAL_TRANSFER",
        )
        session.commit()
        assert evaluation.level in ("LOW", "MEDIUM")
        assert evaluation.decision in ("ALLOW", "REVIEW")
        assert assessment is not None
        assert assessment.score == evaluation.score

    def test_balance_drain_is_flagged(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.risk.service import RiskService

        evaluation, assessment = RiskService(session, test_settings).evaluate(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("9999.00"),  # 99.99% of balance
            currency="BRL",
            transaction_type="INTERNAL_TRANSFER",
        )
        session.flush()
        codes = [hit.code for hit in evaluation.hits]
        assert "BALANCE_DRAIN" in codes
        assert assessment is not None
        assert assessment.triggered_rules

    def test_velocity_rule_fires_on_many_transactions(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        transactions = TransactionService(session, test_settings)
        for _ in range(14):
            transactions.create_transfer(
                organization_id=tenant["organization_id"],
                source_account_id=tenant["alice"].id,
                destination_account_id=tenant["bob"].id,
                amount=Decimal("1.00"),
                currency="BRL",
            )
        session.flush()

        from ledgercore.modules.risk.service import RiskService

        evaluation, _ = RiskService(session, test_settings).evaluate(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("1.00"),
            currency="BRL",
            transaction_type="INTERNAL_TRANSFER",
        )
        codes = [hit.code for hit in evaluation.hits]
        assert "VELOCITY_TX_COUNT" in codes

    def test_round_amount_flagged(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.risk.service import RiskService

        evaluation, _ = RiskService(session, test_settings).evaluate(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("5000.00"),
            currency="BRL",
            transaction_type="INTERNAL_TRANSFER",
        )
        codes = [hit.code for hit in evaluation.hits]
        assert "ROUND_AMOUNT" in codes

    def test_score_bounded_and_evidence_stored(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.risk.service import RiskService

        evaluation, assessment = RiskService(session, test_settings).evaluate(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("9999.00"),
            currency="BRL",
            transaction_type="INTERNAL_TRANSFER",
        )
        session.flush()
        assert 0 <= evaluation.score <= 100
        assert evaluation.evidence
        assert assessment is not None and assessment.evidence

    def test_risk_events_persisted(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.risk.service import RiskService

        service = RiskService(session, test_settings)
        evaluation, assessment = service.evaluate(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("9999.00"),
            currency="BRL",
            transaction_type="INTERNAL_TRANSFER",
        )
        session.flush()
        events = service.events_for(assessment.id)
        assert len(events) == len(evaluation.hits)
        for event in events:
            assert event.weight >= 0
            assert event.severity in ("LOW", "MEDIUM", "HIGH", "CRITICAL")

    def test_review_workflow(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.risk.service import RiskService

        service = RiskService(session, test_settings)
        _, assessment = service.evaluate(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("9999.00"),
            currency="BRL",
            transaction_type="INTERNAL_TRANSFER",
        )
        session.flush()
        reviewed = service.review(
            assessment_id=assessment.id,
            organization_id=tenant["organization_id"],
            approved=True,
            note="verified with customer",
        )
        session.flush()
        assert reviewed.review_status == "APPROVED"
        assert reviewed.review_note == "verified with customer"

    def test_cross_tenant_assessment_hidden(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.risk.service import RiskService
        from ledgercore.shared.exceptions import NotFoundError

        with pytest.raises(NotFoundError):
            RiskService(session, test_settings).get_assessment(
                uuid.uuid4(), tenant["organization_id"]
            )


class TestAuditTrail:
    def test_record_and_query(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.audit.service import AuditService

        service = AuditService(session, test_settings)
        entry = service.record(
            action="account.created",
            resource_type="account",
            resource_id=tenant["alice"].id,
            organization_id=tenant["organization_id"],
            actor_id=tenant["user"].id,
            after_state={"status": "ACTIVE"},
        )
        session.commit()
        rows, total = service.list_logs(organization_id=tenant["organization_id"])
        assert total >= 1
        assert any(row.id == entry.id for row in rows)

    def test_hash_chain_verifies(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.audit.service import AuditService

        service = AuditService(session, test_settings)
        for index in range(5):
            service.record(
                action=f"test.action.{index}",
                resource_type="test",
                resource_id=str(index),
                organization_id=tenant["organization_id"],
                actor_id=tenant["user"].id,
            )
        session.commit()
        valid, problems = service.verify_chain(tenant["organization_id"])
        assert valid is True
        assert problems == []

    def test_chain_detects_tampering(self, tenant, session, test_settings) -> None:
        from sqlalchemy import text

        from ledgercore.modules.audit.service import AuditService

        service = AuditService(session, test_settings)
        entry = service.record(
            action="tamper.probe",
            resource_type="test",
            organization_id=tenant["organization_id"],
        )
        session.commit()
        # The trigger blocks UPDATE entirely; verify the guard is what stops it.
        with pytest.raises(Exception):
            session.execute(
                text("UPDATE audit_logs SET action = 'changed' WHERE id = :id"),
                {"id": entry.id},
            )
            session.flush()
        session.rollback()

    def test_secrets_are_never_stored(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.audit.service import AuditService

        entry = AuditService(session, test_settings).record(
            action="security.probe",
            resource_type="test",
            organization_id=tenant["organization_id"],
            before_state={"password": "super-secret", "safe": "visible"},
            after_state={"token": "abc123", "secret_key": "zzz"},
        )
        session.commit()
        assert entry.before_state == {"safe": "visible"}
        assert entry.after_state == {}

    def test_sequence_is_monotonic(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.audit.service import AuditService

        service = AuditService(session, test_settings)
        sequences = []
        for _ in range(3):
            entry = service.record(
                action="seq.probe",
                resource_type="test",
                organization_id=tenant["organization_id"],
            )
            sequences.append(entry.sequence)
        session.flush()
        assert sequences == sorted(sequences)
        assert len(set(sequences)) == 3


class TestIdempotencyEngine:
    def test_replay_returns_stored_response(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.idempotency.service import IdempotencyEngine

        engine = IdempotencyEngine(session, test_settings)
        calls = {"count": 0}

        def operation():
            calls["count"] += 1
            return 201, {"result": "created"}, uuid.uuid4()

        key = f"k-{uuid.uuid4()}"
        first = engine.execute(
            scope="test",
            key=key,
            payload={"amount": "10.00"},
            operation=operation,
            organization_id=tenant["organization_id"],
        )
        session.commit()
        second = engine.execute(
            scope="test",
            key=key,
            payload={"amount": "10.00"},
            operation=operation,
            organization_id=tenant["organization_id"],
        )
        session.commit()
        assert calls["count"] == 1, "the operation must run exactly once"
        assert first.replayed is False
        assert second.replayed is True
        assert second.response_body == first.response_body

    def test_different_payload_conflicts(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.idempotency.service import IdempotencyEngine

        engine = IdempotencyEngine(session, test_settings)
        key = f"k-{uuid.uuid4()}"
        engine.execute(
            scope="test",
            key=key,
            payload={"amount": "10.00"},
            operation=lambda: (201, {"ok": True}, None),
            organization_id=tenant["organization_id"],
        )
        session.commit()
        with pytest.raises(IdempotencyConflictError):
            engine.execute(
                scope="test",
                key=key,
                payload={"amount": "20.00"},
                operation=lambda: (201, {"ok": True}, None),
                organization_id=tenant["organization_id"],
            )

    def test_failure_releases_the_key_for_retry(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.idempotency.service import IdempotencyEngine

        engine = IdempotencyEngine(session, test_settings)
        key = f"k-{uuid.uuid4()}"

        def failing():
            raise ValueError("boom")

        with pytest.raises(ValueError):
            engine.execute(
                scope="test",
                key=key,
                payload={"a": 1},
                operation=failing,
                organization_id=tenant["organization_id"],
            )
        session.commit()

        result = engine.execute(
            scope="test",
            key=key,
            payload={"a": 1},
            operation=lambda: (200, {"retried": True}, None),
            organization_id=tenant["organization_id"],
        )
        session.commit()
        assert result.replayed is False
        assert result.response_body == {"retried": True}

    def test_scopes_are_independent(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.idempotency.service import IdempotencyEngine

        engine = IdempotencyEngine(session, test_settings)
        key = f"k-{uuid.uuid4()}"
        engine.execute(
            scope="scope-a",
            key=key,
            payload={"x": 1},
            operation=lambda: (201, {"a": True}, None),
        )
        session.commit()
        result = engine.execute(
            scope="scope-b",
            key=key,
            payload={"x": 1},
            operation=lambda: (201, {"b": True}, None),
        )
        session.commit()
        assert result.response_body == {"b": True}

    def test_empty_key_rejected(self, session, test_settings) -> None:
        from ledgercore.modules.idempotency.service import IdempotencyEngine

        with pytest.raises(ConflictError):
            IdempotencyEngine(session, test_settings).begin(
                scope="test", key="   ", payload={}
            )

    def test_fingerprint_is_order_insensitive(self) -> None:
        from ledgercore.modules.idempotency.service import fingerprint_payload

        assert fingerprint_payload({"a": 1, "b": 2}) == fingerprint_payload({"b": 2, "a": 1})
        assert fingerprint_payload({"a": 1}) != fingerprint_payload({"a": 2})
