"""Integration tests for payments, providers, webhooks and refunds."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from ledgercore.shared.exceptions import ConflictError, ValidationError
from ledgercore.shared.security import sign_payload

pytestmark = pytest.mark.integration


@pytest.fixture()
def payment_service(session, test_settings):
    from ledgercore.modules.payments.service import PaymentService

    return PaymentService(session, test_settings)


class TestPaymentLifecycle:
    def test_authorize_capture_settle(self, tenant, session, payment_service) -> None:
        result = payment_service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal("300.00"),
            currency="BRL",
            provider_code="simulated_fast",
        )
        session.commit()
        assert result.payment.status == "AUTHORIZED"

        payment_service.capture(
            payment_id=result.payment.id, organization_id=tenant["organization_id"]
        )
        session.commit()
        assert result.payment.status == "CAPTURED"

        payment_service.settle(
            payment_id=result.payment.id,
            organization_id=tenant["organization_id"],
            provider_fee=Decimal("5.00"),
        )
        session.commit()
        assert result.payment.status == "SETTLED"
        assert result.payment.fee_amount == Decimal("5.00")
        assert result.payment.net_amount == Decimal("295.00")

    def test_authorization_holds_funds(self, tenant, session, payment_service) -> None:
        from ledgercore.modules.balances.service import BalanceService

        balances = BalanceService(session)
        before = balances.summary(tenant["alice"]).available_balance
        payment_service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal("500.00"),
            currency="BRL",
            provider_code="simulated_fast",
        )
        session.flush()
        after = balances.summary(tenant["alice"])
        assert after.available_balance == before - Decimal("500.00")
        assert after.ledger_balance == before, "authorization must not move ledger money"

    def test_declined_payment_releases_hold(self, tenant, session, payment_service) -> None:
        from ledgercore.modules.balances.service import BalanceService

        balances = BalanceService(session)
        before = balances.summary(tenant["alice"]).available_balance
        result = payment_service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal("100.00"),
            currency="BRL",
            provider_code="simulated_fast",
            metadata={"simulate": "DECLINED"},
        )
        session.commit()
        assert result.payment.status == "REJECTED"
        after = balances.summary(tenant["alice"])
        assert after.available_balance == before, "decline must release the hold"
        assert after.reserved_amount == Decimal("0")

    def test_provider_timeout_keeps_payment_pending(self, tenant, session, payment_service) -> None:
        result = payment_service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal("100.00"),
            currency="BRL",
            provider_code="simulated_fast",
            metadata={"simulate": "TIMEOUT"},
        )
        session.commit()
        assert result.payment.status == "AUTHORIZING"
        assert result.payment.failure_code == "provider_timeout"

    def test_provider_unavailable_marks_failed(self, tenant, session, payment_service) -> None:
        result = payment_service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal("100.00"),
            currency="BRL",
            provider_code="simulated_fast",
            metadata={"simulate": "UNAVAILABLE"},
        )
        session.commit()
        assert result.payment.status == "FAILED"

    def test_capture_requires_authorization(self, tenant, session, payment_service) -> None:
        result = payment_service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal("100.00"),
            currency="BRL",
            provider_code="simulated_fast",
            auto_authorize=False,
        )
        session.flush()
        with pytest.raises(ConflictError, match="only AUTHORIZED payments can be captured"):
            payment_service.capture(
                payment_id=result.payment.id, organization_id=tenant["organization_id"]
            )

    def test_cancel_releases_hold(self, tenant, session, payment_service) -> None:
        from ledgercore.modules.balances.service import BalanceService

        balances = BalanceService(session)
        result = payment_service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal("200.00"),
            currency="BRL",
            provider_code="simulated_fast",
        )
        session.flush()
        payment_service.cancel(
            payment_id=result.payment.id,
            organization_id=tenant["organization_id"],
            reason="customer cancelled",
        )
        session.commit()
        assert result.payment.status == "CANCELLED"
        assert balances.summary(tenant["alice"]).reserved_amount == Decimal("0")


class TestRefunds:
    def _settled_payment(self, tenant, session, payment_service, amount: str = "500.00"):
        result = payment_service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal(amount),
            currency="BRL",
            provider_code="simulated_fast",
        )
        session.flush()
        payment_service.capture(
            payment_id=result.payment.id, organization_id=tenant["organization_id"]
        )
        session.flush()
        return result.payment

    def test_full_refund(self, tenant, session, payment_service) -> None:
        payment = self._settled_payment(tenant, session, payment_service)
        refund = payment_service.refund(
            payment_id=payment.id,
            organization_id=tenant["organization_id"],
            reason="customer request",
        )
        session.commit()
        assert refund.status == "COMPLETED"
        assert refund.amount == Decimal("500.00")
        assert payment.status == "REFUNDED"

    def test_partial_refunds_accumulate(self, tenant, session, payment_service) -> None:
        payment = self._settled_payment(tenant, session, payment_service)
        payment_service.refund(
            payment_id=payment.id,
            organization_id=tenant["organization_id"],
            amount=Decimal("100.00"),
        )
        session.flush()
        assert payment.status == "PARTIALLY_REFUNDED"
        assert payment.refundable_amount == Decimal("400.00")

        payment_service.refund(
            payment_id=payment.id,
            organization_id=tenant["organization_id"],
            amount=Decimal("400.00"),
        )
        session.commit()
        assert payment.status == "REFUNDED"
        assert payment.refunded_amount == Decimal("500.00")

    def test_over_refund_rejected(self, tenant, session, payment_service) -> None:
        payment = self._settled_payment(tenant, session, payment_service)
        with pytest.raises(ValidationError, match="exceeds"):
            payment_service.refund(
                payment_id=payment.id,
                organization_id=tenant["organization_id"],
                amount=Decimal("600.00"),
            )

    def test_refund_restores_customer_balance(self, tenant, session, payment_service) -> None:
        from ledgercore.modules.balances.service import BalanceService

        balances = BalanceService(session)
        before = balances.summary(tenant["alice"]).ledger_balance
        payment = self._settled_payment(tenant, session, payment_service, "250.00")
        session.flush()
        assert balances.summary(tenant["alice"]).ledger_balance == before - Decimal("250.00")
        payment_service.refund(
            payment_id=payment.id, organization_id=tenant["organization_id"]
        )
        session.commit()
        assert balances.summary(tenant["alice"]).ledger_balance == before


class TestWebhooks:
    def _payload(self) -> tuple[dict, bytes]:
        import json

        payload = {
            "event_id": f"evt-{uuid.uuid4().hex[:10]}",
            "event_type": "payment.settled",
            "data": {"payment_reference": "PAY-UNKNOWN"},
        }
        return payload, json.dumps(payload).encode()

    def test_valid_signature_accepted(self, tenant, session, payment_service, test_settings) -> None:
        payload, raw = self._payload()
        signature = sign_payload(raw, test_settings.webhook_secret_current)
        event = payment_service.process_webhook(
            provider_code="simulated_fast", payload=payload, raw_body=raw, signature=signature
        )
        session.commit()
        assert event.signature_valid is True
        assert event.processed is True

    def test_invalid_signature_rejected(self, tenant, session, payment_service) -> None:
        payload, raw = self._payload()
        with pytest.raises(ValidationError, match="signature"):
            payment_service.process_webhook(
                provider_code="simulated_fast",
                payload=payload,
                raw_body=raw,
                signature="t=1,v1=deadbeef",
            )

    def test_missing_signature_rejected(self, tenant, session, payment_service) -> None:
        payload, raw = self._payload()
        with pytest.raises(ValidationError, match="signature"):
            payment_service.process_webhook(
                provider_code="simulated_fast", payload=payload, raw_body=raw, signature=None
            )

    def test_stale_timestamp_rejected(self, tenant, session, payment_service, test_settings) -> None:
        import time

        payload, raw = self._payload()
        stale = int(time.time()) - 100000
        signature = sign_payload(raw, test_settings.webhook_secret_current, timestamp=stale)
        with pytest.raises(ValidationError, match="signature"):
            payment_service.process_webhook(
                provider_code="simulated_fast", payload=payload, raw_body=raw, signature=signature
            )

    def test_duplicate_webhook_is_idempotent(
        self, tenant, session, payment_service, test_settings
    ) -> None:
        payload, raw = self._payload()
        signature = sign_payload(raw, test_settings.webhook_secret_current)
        first = payment_service.process_webhook(
            provider_code="simulated_fast", payload=payload, raw_body=raw, signature=signature
        )
        session.commit()
        second = payment_service.process_webhook(
            provider_code="simulated_fast", payload=payload, raw_body=raw, signature=signature
        )
        session.commit()
        assert second.id == first.id, "a duplicate delivery must not create a new event"
        assert second.delivery_attempt >= 2

    def test_slow_provider_settles_on_webhook(self, tenant, session, payment_service, test_settings) -> None:
        import json

        result = payment_service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal("150.00"),
            currency="BRL",
            provider_code="simulated_slow",
        )
        session.flush()
        assert result.payment.status == "AUTHORIZING"

        payload = {
            "event_id": f"evt-{uuid.uuid4().hex[:10]}",
            "event_type": "payment.authorized",
            "data": {"payment_reference": result.payment.reference},
        }
        raw = json.dumps(payload).encode()
        signature = sign_payload(raw, test_settings.webhook_secret_current)
        payment_service.process_webhook(
            provider_code="simulated_slow", payload=payload, raw_body=raw, signature=signature
        )
        session.commit()
        assert result.payment.status == "AUTHORIZED"


class TestPaymentStateMachine:
    def test_illegal_transition_rejected(self, tenant, session, payment_service) -> None:
        result = payment_service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal("100.00"),
            currency="BRL",
            provider_code="simulated_fast",
            auto_authorize=False,
        )
        session.flush()
        from ledgercore.modules.payments.models import PaymentStatus
        from ledgercore.shared.exceptions import InvalidStateTransitionError

        with pytest.raises(InvalidStateTransitionError):
            payment_service._transition(result.payment, PaymentStatus.SETTLED)

    def test_currency_must_match_account(self, tenant, session, payment_service) -> None:
        with pytest.raises(ValidationError, match="currency"):
            payment_service.create_payment(
                organization_id=tenant["organization_id"],
                source_account_id=tenant["alice"].id,
                amount=Decimal("100.00"),
                currency="USD",
                provider_code="simulated_fast",
            )
