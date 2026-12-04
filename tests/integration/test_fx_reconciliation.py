"""Integration tests for multi-currency FX and the reconciliation engine."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest

from ledgercore.shared.database.base import utcnow
from ledgercore.shared.exceptions import NotFoundError, ValidationError

pytestmark = pytest.mark.integration


@pytest.fixture()
def usd_account(tenant, session, test_settings):
    from ledgercore.modules.accounts.service import AccountService

    account = AccountService(session, test_settings).create(
        organization_id=tenant["organization_id"],
        account_type="CHECKING",
        currency="USD",
        display_name="USD Account",
    )
    session.flush()
    return account


@pytest.fixture()
def seeded_rates(reference_data, session, test_settings):
    """Seed the default simulated exchange rates for FX tests."""
    from ledgercore.modules.currencies.service import CurrencyService

    CurrencyService(session, test_settings).seed_default_rates()
    session.flush()
    return reference_data


class TestExchangeRates:
    def test_rate_lookup_direct(self, session, test_settings, seeded_rates) -> None:
        from ledgercore.modules.currencies.service import CurrencyService

        service = CurrencyService(session, test_settings)
        rate, inverted = service.latest_rate("USD", "BRL")
        assert rate.rate == Decimal("5.42")
        assert inverted is False

    def test_rate_lookup_inverted(self, session, test_settings, seeded_rates) -> None:
        from ledgercore.modules.currencies.service import CurrencyService

        service = CurrencyService(session, test_settings)
        _rate, inverted = service.latest_rate("BRL", "USD")
        assert inverted is True

    def test_same_currency_rate_rejected(self, session, test_settings, seeded_rates) -> None:
        from ledgercore.modules.currencies.service import CurrencyService

        with pytest.raises(ValidationError):
            CurrencyService(session, test_settings).latest_rate("BRL", "BRL")

    def test_unknown_pair_raises(self, session, test_settings, seeded_rates) -> None:
        from ledgercore.modules.currencies.service import CurrencyService

        with pytest.raises(NotFoundError):
            CurrencyService(session, test_settings).latest_rate("ZWL", "XYZ")

    def test_rate_history_is_append_only(self, session, test_settings, seeded_rates) -> None:
        from ledgercore.modules.currencies.service import CurrencyService

        service = CurrencyService(session, test_settings)
        before = len(service.rate_history("USD", "BRL"))
        service.record_rate(base="USD", quote="BRL", rate=Decimal("5.99"))
        session.flush()
        after = service.rate_history("USD", "BRL")
        assert len(after) == before + 1
        assert after[0].rate == Decimal("5.99")


class TestQuotes:
    def test_quote_freezes_rate_and_arithmetic(self, tenant, session, test_settings, seeded_rates) -> None:
        from ledgercore.modules.currencies.service import CurrencyService

        quote = CurrencyService(session, test_settings).create_quote(
            organization_id=tenant["organization_id"],
            source_currency="BRL",
            target_currency="USD",
            source_amount=Decimal("1000.00"),
        )
        session.flush()
        # 1000 / 5.42 = 184.5018... -> 184.50 at 2 decimals
        assert quote.target_amount.amount == Decimal("184.50")
        assert quote.applied_rate > 0
        assert quote.quote.expires_at > utcnow()

    def test_quote_with_spread(self, tenant, session, test_settings, seeded_rates) -> None:
        from ledgercore.modules.currencies.service import CurrencyService

        service = CurrencyService(session, test_settings)
        no_spread = service.create_quote(
            organization_id=tenant["organization_id"],
            source_currency="BRL",
            target_currency="USD",
            source_amount=Decimal("1000.00"),
            spread_bps=0,
        )
        with_spread = service.create_quote(
            organization_id=tenant["organization_id"],
            source_currency="BRL",
            target_currency="USD",
            source_amount=Decimal("1000.00"),
            spread_bps=100,
        )
        session.flush()
        assert with_spread.target_amount.amount < no_spread.target_amount.amount

    def test_quote_fee_reduces_target(self, tenant, session, test_settings, seeded_rates) -> None:
        from ledgercore.modules.currencies.service import CurrencyService

        quote = CurrencyService(session, test_settings).create_quote(
            organization_id=tenant["organization_id"],
            source_currency="BRL",
            target_currency="USD",
            source_amount=Decimal("1000.00"),
            fee_rate=Decimal("0.01"),
        )
        session.flush()
        assert quote.fee.amount == Decimal("1.85")
        assert quote.target_amount.amount == Decimal("184.50") - Decimal("1.85")

    def test_expired_quote_cannot_be_consumed(self, tenant, session, test_settings, seeded_rates) -> None:
        from ledgercore.modules.currencies.service import CurrencyService

        service = CurrencyService(session, test_settings)
        quote = service.create_quote(
            organization_id=tenant["organization_id"],
            source_currency="BRL",
            target_currency="USD",
            source_amount=Decimal("100.00"),
        )
        session.flush()
        quote.quote.expires_at = utcnow() - timedelta(seconds=1)
        session.flush()
        with pytest.raises(ValidationError, match="expired"):
            service.consume_quote(quote.quote, uuid.uuid4())

    def test_quote_cannot_be_consumed_twice(self, tenant, session, test_settings, seeded_rates) -> None:
        from ledgercore.modules.currencies.service import CurrencyService

        service = CurrencyService(session, test_settings)
        quote = service.create_quote(
            organization_id=tenant["organization_id"],
            source_currency="BRL",
            target_currency="USD",
            source_amount=Decimal("100.00"),
        )
        session.flush()
        service.consume_quote(quote.quote, uuid.uuid4())
        session.flush()
        with pytest.raises(ValidationError):
            service.consume_quote(quote.quote, uuid.uuid4())


class TestConversion:
    def test_conversion_moves_value_and_preserves_rate(
        self, tenant, session, test_settings, usd_account, seeded_rates
    ) -> None:
        from ledgercore.modules.balances.service import BalanceService
        from ledgercore.modules.currencies.fx import FXService
        from ledgercore.modules.currencies.service import CurrencyService

        quotes = CurrencyService(session, test_settings)
        quote = quotes.create_quote(
            organization_id=tenant["organization_id"],
            source_currency="BRL",
            target_currency="USD",
            source_amount=Decimal("1000.00"),
        )
        session.flush()
        conversion = FXService(session, test_settings).convert(
            organization_id=tenant["organization_id"],
            quote_id=quote.quote.id,
            source_account_id=tenant["alice"].id,
            target_account_id=usd_account.id,
        )
        session.commit()

        assert conversion.source_amount == Decimal("1000.00")
        assert conversion.applied_rate == quote.applied_rate
        assert conversion.target_amount == Decimal("184.50")
        assert len(conversion.journal_ids) >= 2

        balances = BalanceService(session)
        assert balances.summary(tenant["alice"]).ledger_balance == Decimal("9000.00")
        assert balances.summary(usd_account).ledger_balance == Decimal("184.50")

    def test_conversion_journals_are_balanced(self, tenant, session, test_settings, usd_account, seeded_rates) -> None:
        from sqlalchemy import select

        from ledgercore.modules.currencies.fx import FXService
        from ledgercore.modules.currencies.service import CurrencyService
        from ledgercore.modules.ledger.models import Journal

        quote = CurrencyService(session, test_settings).create_quote(
            organization_id=tenant["organization_id"],
            source_currency="BRL",
            target_currency="USD",
            source_amount=Decimal("500.00"),
        )
        session.flush()
        conversion = FXService(session, test_settings).convert(
            organization_id=tenant["organization_id"],
            quote_id=quote.quote.id,
            source_account_id=tenant["alice"].id,
            target_account_id=usd_account.id,
        )
        session.flush()
        journals = session.execute(
            select(Journal).where(Journal.id.in_(conversion.journal_ids))
        ).scalars().all()
        assert journals
        for journal in journals:
            assert journal.total_debit == journal.total_credit
            assert journal.functional_total_debit == journal.functional_total_credit

    def test_conversion_currency_must_match_quote(
        self, tenant, session, test_settings, seeded_rates
    ) -> None:
        from ledgercore.modules.currencies.fx import FXService
        from ledgercore.modules.currencies.service import CurrencyService

        quote = CurrencyService(session, test_settings).create_quote(
            organization_id=tenant["organization_id"],
            source_currency="USD",
            target_currency="BRL",
            source_amount=Decimal("100.00"),
        )
        session.flush()
        with pytest.raises(ValidationError, match="does not match"):
            FXService(session, test_settings).convert(
                organization_id=tenant["organization_id"],
                quote_id=quote.quote.id,
                source_account_id=tenant["alice"].id,  # BRL, not USD
                target_account_id=tenant["bob"].id,
            )


class TestReconciliation:
    def _payment(self, tenant, session, test_settings, amount="100.00", reference=None):
        from ledgercore.modules.payments.service import PaymentService

        service = PaymentService(session, test_settings)
        result = service.create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal(amount),
            currency="BRL",
            provider_code="simulated_fast",
            external_reference=reference,
        )
        session.flush()
        service.capture(payment_id=result.payment.id, organization_id=tenant["organization_id"])
        session.flush()
        return result.payment

    def test_exact_match_by_external_reference(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.reconciliation.models import ReconciliationSource
        from ledgercore.modules.reconciliation.service import ReconciliationService

        payment = self._payment(tenant, session, test_settings, reference="EXT-001")
        session.flush()
        now = utcnow()
        run = ReconciliationService(session, test_settings).run_with_records(
            organization_id=tenant["organization_id"],
            source_type=ReconciliationSource.PAYMENT_PROVIDER,
            provider_code="simulated_fast",
            period_start=now - timedelta(hours=1),
            period_end=now + timedelta(hours=1),
            external_records=[
                ReconciliationService(session, test_settings)._normalize(
                    {
                        "external_reference": "EXT-001",
                        "amount": "100.00",
                        "currency": "BRL",
                        "occurred_at": payment.created_at.isoformat(),
                    },
                    source="test",
                    line_no=1,
                )
            ],
        )
        session.commit()
        assert run.matched_count == 1
        assert run.status == "COMPLETED"

    def test_missing_internal_detected(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.reconciliation.models import ReconciliationSource
        from ledgercore.modules.reconciliation.service import ReconciliationService

        now = utcnow()
        service = ReconciliationService(session, test_settings)
        run = service.run_with_records(
            organization_id=tenant["organization_id"],
            source_type=ReconciliationSource.CSV_FILE,
            period_start=now - timedelta(hours=1),
            period_end=now + timedelta(hours=1),
            external_records=[
                service._normalize(
                    {
                        "external_reference": "GHOST-1",
                        "amount": "77.00",
                        "currency": "BRL",
                        "occurred_at": now.isoformat(),
                    },
                    source="test",
                    line_no=1,
                )
            ],
        )
        session.commit()
        assert run.missing_internal_count == 1

    def test_missing_external_detected(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.reconciliation.models import ReconciliationSource
        from ledgercore.modules.reconciliation.service import ReconciliationService

        self._payment(tenant, session, test_settings, reference="EXT-ONLY")
        session.flush()
        now = utcnow()
        run = ReconciliationService(session, test_settings).run_with_records(
            organization_id=tenant["organization_id"],
            source_type=ReconciliationSource.PAYMENT_PROVIDER,
            provider_code="simulated_fast",
            period_start=now - timedelta(hours=1),
            period_end=now + timedelta(hours=1),
            external_records=[],
        )
        session.commit()
        assert run.missing_external_count >= 1

    def test_amount_mismatch_detected(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.reconciliation.models import ReconciliationSource
        from ledgercore.modules.reconciliation.service import ReconciliationService

        payment = self._payment(tenant, session, test_settings, reference="EXT-MISMATCH")
        session.flush()
        now = utcnow()
        service = ReconciliationService(session, test_settings)
        run = service.run_with_records(
            organization_id=tenant["organization_id"],
            source_type=ReconciliationSource.PAYMENT_PROVIDER,
            provider_code="simulated_fast",
            period_start=now - timedelta(hours=1),
            period_end=now + timedelta(hours=1),
            external_records=[
                service._normalize(
                    {
                        "external_reference": "EXT-MISMATCH",
                        "amount": "99.00",
                        "currency": "BRL",
                        "occurred_at": payment.created_at.isoformat(),
                    },
                    source="test",
                    line_no=1,
                )
            ],
        )
        session.commit()
        assert run.mismatched_count == 1

    def test_currency_mismatch_detected(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.reconciliation.models import ReconciliationSource
        from ledgercore.modules.reconciliation.service import ReconciliationService

        payment = self._payment(tenant, session, test_settings, reference="EXT-CCY")
        session.flush()
        now = utcnow()
        service = ReconciliationService(session, test_settings)
        run = service.run_with_records(
            organization_id=tenant["organization_id"],
            source_type=ReconciliationSource.PAYMENT_PROVIDER,
            provider_code="simulated_fast",
            period_start=now - timedelta(hours=1),
            period_end=now + timedelta(hours=1),
            external_records=[
                service._normalize(
                    {
                        "external_reference": "EXT-CCY",
                        "amount": "100.00",
                        "currency": "USD",
                        "occurred_at": payment.created_at.isoformat(),
                    },
                    source="test",
                    line_no=1,
                )
            ],
        )
        session.commit()
        assert run.mismatched_count == 1

    def test_duplicate_external_record_classified(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.reconciliation.models import ReconciliationSource
        from ledgercore.modules.reconciliation.service import ReconciliationService

        payment = self._payment(tenant, session, test_settings, reference="EXT-DUP")
        session.flush()
        now = utcnow()
        service = ReconciliationService(session, test_settings)
        record = {
            "external_reference": "EXT-DUP",
            "amount": "100.00",
            "currency": "BRL",
            "occurred_at": payment.created_at.isoformat(),
        }
        run = service.run_with_records(
            organization_id=tenant["organization_id"],
            source_type=ReconciliationSource.PAYMENT_PROVIDER,
            provider_code="simulated_fast",
            period_start=now - timedelta(hours=1),
            period_end=now + timedelta(hours=1),
            external_records=[
                service._normalize(record, source="test", line_no=1),
                service._normalize(record, source="test", line_no=2),
            ],
        )
        session.commit()
        assert run.duplicate_count == 1
        assert run.matched_count == 1

    def test_csv_parsing_validates_schema(self, session, test_settings) -> None:
        from ledgercore.modules.reconciliation.service import ReconciliationService

        service = ReconciliationService(session, test_settings)
        csv_content = (
            "external_reference,amount,currency,occurred_at\n"
            "EXT-1,10.50,BRL,2026-01-01T10:00:00+00:00\n"
        )
        records = service.parse_csv(csv_content)
        assert len(records) == 1
        assert records[0].amount == Decimal("10.50")

        with pytest.raises(ValidationError, match="missing required columns"):
            service.parse_csv("foo,bar\n1,2\n")

    def test_csv_rejects_naive_timestamp(self, session, test_settings) -> None:
        from ledgercore.modules.reconciliation.service import ReconciliationService

        service = ReconciliationService(session, test_settings)
        csv_content = (
            "external_reference,amount,currency,occurred_at\n"
            "EXT-1,10.50,BRL,2026-01-01T10:00:00\n"
        )
        with pytest.raises(ValidationError, match="timezone"):
            service.parse_csv(csv_content)

    def test_csv_rejects_excess_precision(self, session, test_settings) -> None:
        from ledgercore.modules.reconciliation.service import ReconciliationService

        service = ReconciliationService(session, test_settings)
        csv_content = (
            "external_reference,amount,currency,occurred_at\n"
            "EXT-1,10.505,BRL,2026-01-01T10:00:00+00:00\n"
        )
        with pytest.raises(ValidationError, match="precision"):
            service.parse_csv(csv_content)

    def test_exception_resolution_is_logged(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.reconciliation.models import (
            ReconciliationItemStatus,
            ReconciliationSource,
        )
        from ledgercore.modules.reconciliation.service import ReconciliationService

        now = utcnow()
        service = ReconciliationService(session, test_settings)
        run = service.run_with_records(
            organization_id=tenant["organization_id"],
            source_type=ReconciliationSource.CSV_FILE,
            period_start=now - timedelta(hours=1),
            period_end=now + timedelta(hours=1),
            external_records=[
                service._normalize(
                    {
                        "external_reference": "EXC-1",
                        "amount": "10.00",
                        "currency": "BRL",
                        "occurred_at": now.isoformat(),
                    },
                    source="test",
                    line_no=1,
                )
            ],
        )
        session.commit()
        items = service.list_items(run.id, tenant["organization_id"])
        assert items
        resolved = service.resolve_exception(
            item_id=items[0].id,
            organization_id=tenant["organization_id"],
            resolution=ReconciliationItemStatus.RESOLVED,
            note="verified against provider portal",
        )
        session.commit()
        assert resolved.status == "RESOLVED"

        from sqlalchemy import select

        from ledgercore.modules.reconciliation.models import ReconciliationExceptionLog

        logs = session.execute(
            select(ReconciliationExceptionLog).where(
                ReconciliationExceptionLog.item_id == resolved.id
            )
        ).scalars().all()
        assert len(logs) == 1
        assert logs[0].previous_status == "MISSING_INTERNAL"

