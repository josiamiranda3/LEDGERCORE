"""Integration tests for reservations, limits and the fee engine."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from ledgercore.shared.exceptions import ConflictError, LimitExceededError, ValidationError

pytestmark = pytest.mark.integration


class TestReservations:
    def test_reservation_reduces_available_not_ledger(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.balances.service import BalanceService
        from ledgercore.modules.reservations.service import ReservationService

        balances = BalanceService(session)
        before = balances.summary(tenant["alice"])
        ReservationService(session, test_settings).create(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("200.00"),
            currency="BRL",
            ttl_seconds=600,
        )
        session.flush()
        after = balances.summary(tenant["alice"])
        assert after.ledger_balance == before.ledger_balance
        assert after.reserved_amount == Decimal("200.00")
        assert after.available_balance == before.available_balance - Decimal("200.00")

    def test_reservation_beyond_available_rejected(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.reservations.service import ReservationService

        with pytest.raises(Exception):
            ReservationService(session, test_settings).create(
                organization_id=tenant["organization_id"],
                account_id=tenant["alice"].id,
                amount=Decimal("999999.00"),
                currency="BRL",
            )
            session.flush()

    def test_confirm_consumes_hold(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.balances.service import BalanceService
        from ledgercore.modules.reservations.service import ReservationService

        service = ReservationService(session, test_settings)
        reservation = service.create(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("300.00"),
            currency="BRL",
            ttl_seconds=600,
        )
        session.flush()
        service.confirm(
            reservation_id=reservation.id, organization_id=tenant["organization_id"]
        )
        session.flush()
        balance = BalanceService(session).summary(tenant["alice"])
        assert reservation.status == "CONFIRMED"
        assert balance.reserved_amount == Decimal("0")
        assert balance.ledger_balance == Decimal("10000.00"), "confirmation alone moves no money"

    def test_release_returns_hold(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.balances.service import BalanceService
        from ledgercore.modules.reservations.service import ReservationService

        service = ReservationService(session, test_settings)
        reservation = service.create(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("300.00"),
            currency="BRL",
            ttl_seconds=600,
        )
        session.flush()
        service.release(
            reservation_id=reservation.id,
            organization_id=tenant["organization_id"],
            reason="test",
        )
        session.flush()
        assert BalanceService(session).summary(tenant["alice"]).reserved_amount == Decimal("0")

    def test_double_release_rejected(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.reservations.service import ReservationService

        service = ReservationService(session, test_settings)
        reservation = service.create(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("300.00"),
            currency="BRL",
        )
        session.flush()
        service.release(
            reservation_id=reservation.id,
            organization_id=tenant["organization_id"],
            reason="first",
        )
        session.flush()
        with pytest.raises(ConflictError):
            service.release(
                reservation_id=reservation.id,
                organization_id=tenant["organization_id"],
                reason="second",
            )

    def test_expiry_releases_hold_once(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.balances.service import BalanceService
        from ledgercore.modules.reservations.service import ReservationService

        service = ReservationService(session, test_settings)
        reservation = service.create(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("400.00"),
            currency="BRL",
            ttl_seconds=1,
        )
        session.flush()
        # Force expiry rather than sleeping in the test suite.
        reservation.expires_at = reservation.expires_at - timedelta(seconds=10)
        session.flush()
        assert service.expire_due() >= 1
        session.flush()
        assert BalanceService(session).summary(tenant["alice"]).reserved_amount == Decimal("0")
        assert service.expire_due() == 0, "the same hold must never be released twice"

    def test_confirm_after_release_rejected(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.reservations.service import ReservationService

        service = ReservationService(session, test_settings)
        reservation = service.create(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("100.00"),
            currency="BRL",
        )
        session.flush()
        service.release(
            reservation_id=reservation.id,
            organization_id=tenant["organization_id"],
            reason="released",
        )
        session.flush()
        with pytest.raises(ConflictError):
            service.confirm(
                reservation_id=reservation.id, organization_id=tenant["organization_id"]
            )


class TestLimits:
    def test_per_transaction_limit_enforced(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.limits.models import LimitScope, LimitWindow
        from ledgercore.modules.limits.service import LimitService

        service = LimitService(session, test_settings)
        service.create_limit(
            organization_id=tenant["organization_id"],
            scope=LimitScope.ACCOUNT,
            scope_id=tenant["alice"].id,
            currency="BRL",
            window=LimitWindow.PER_TRANSACTION,
            max_amount=Decimal("500.00"),
            priority=10,
        )
        session.flush()
        with pytest.raises(LimitExceededError):
            service.check(
                organization_id=tenant["organization_id"],
                account_id=tenant["alice"].id,
                product_id=None,
                currency="BRL",
                amount=Decimal("600.00"),
                transaction_type="INTERNAL_TRANSFER",
            )

    def test_daily_limit_accumulates(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.limits.models import LimitScope, LimitWindow
        from ledgercore.modules.limits.service import LimitService

        service = LimitService(session, test_settings)
        service.create_limit(
            organization_id=tenant["organization_id"],
            scope=LimitScope.ACCOUNT,
            scope_id=tenant["alice"].id,
            currency="BRL",
            window=LimitWindow.DAILY,
            max_amount=Decimal("1000.00"),
            priority=5,
        )
        session.flush()
        kwargs = {
            "organization_id": tenant["organization_id"],
            "account_id": tenant["alice"].id,
            "product_id": None,
            "currency": "BRL",
            "transaction_type": "INTERNAL_TRANSFER",
        }
        service.consume(amount=Decimal("600.00"), **kwargs)
        session.flush()
        with pytest.raises(LimitExceededError):
            service.consume(amount=Decimal("600.00"), **kwargs)

    def test_limit_counts_transactions(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.limits.models import LimitScope, LimitWindow
        from ledgercore.modules.limits.service import LimitService

        service = LimitService(session, test_settings)
        service.create_limit(
            organization_id=tenant["organization_id"],
            scope=LimitScope.ACCOUNT,
            scope_id=tenant["alice"].id,
            currency="BRL",
            window=LimitWindow.DAILY,
            max_amount=Decimal("100000.00"),
            max_count=2,
            priority=5,
        )
        session.flush()
        kwargs = {
            "organization_id": tenant["organization_id"],
            "account_id": tenant["alice"].id,
            "product_id": None,
            "currency": "BRL",
            "transaction_type": "INTERNAL_TRANSFER",
        }
        service.consume(amount=Decimal("10.00"), **kwargs)
        service.consume(amount=Decimal("10.00"), **kwargs)
        session.flush()
        with pytest.raises(LimitExceededError):
            service.consume(amount=Decimal("10.00"), **kwargs)

    def test_different_transaction_types_have_separate_limits(
        self, tenant, session, test_settings
    ) -> None:
        from ledgercore.modules.limits.models import LimitScope, LimitWindow
        from ledgercore.modules.limits.service import LimitService

        service = LimitService(session, test_settings)
        service.create_limit(
            organization_id=tenant["organization_id"],
            scope=LimitScope.ACCOUNT,
            scope_id=tenant["alice"].id,
            currency="BRL",
            window=LimitWindow.DAILY,
            max_amount=Decimal("100.00"),
            transaction_type="PAYMENT",
        )
        session.flush()
        # A transfer is not governed by the PAYMENT-scoped limit.
        service.check(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            product_id=None,
            currency="BRL",
            amount=Decimal("500.00"),
            transaction_type="INTERNAL_TRANSFER",
        )


class TestFees:
    def test_percentage_fee_with_floor(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.fees.models import FeeCalculationType
        from ledgercore.modules.fees.service import FeeService
        from ledgercore.shared.money import Money

        service = FeeService(session, test_settings)
        service.create_rule(
            organization_id=tenant["organization_id"],
            code="PCT_FEE",
            name="Percentage",
            currency="BRL",
            calculation_type=FeeCalculationType.PERCENTAGE,
            percentage_rate=Decimal("0.01"),
            minimum_fee=Decimal("2.00"),
        )
        session.flush()
        quote = service.quote(
            organization_id=tenant["organization_id"],
            currency="BRL",
            amount=Money(Decimal("100.00"), "BRL"),
            transaction_type="INTERNAL_TRANSFER",
        )
        assert quote is not None
        assert quote.fee.amount == Decimal("2.00"), "floor must apply"

        big = service.quote(
            organization_id=tenant["organization_id"],
            currency="BRL",
            amount=Money(Decimal("1000.00"), "BRL"),
            transaction_type="INTERNAL_TRANSFER",
        )
        assert big is not None
        assert big.fee.amount == Decimal("10.00")

    def test_fixed_fee(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.fees.models import FeeCalculationType
        from ledgercore.modules.fees.service import FeeService
        from ledgercore.shared.money import Money

        service = FeeService(session, test_settings)
        service.create_rule(
            organization_id=tenant["organization_id"],
            code="FIXED_FEE",
            name="Fixed",
            currency="BRL",
            calculation_type=FeeCalculationType.FIXED,
            fixed_amount=Decimal("3.50"),
        )
        session.flush()
        quote = service.quote(
            organization_id=tenant["organization_id"],
            currency="BRL",
            amount=Money(Decimal("100.00"), "BRL"),
            transaction_type="INTERNAL_TRANSFER",
        )
        assert quote is not None and quote.fee.amount == Decimal("3.50")

    def test_cap_applies(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.fees.models import FeeCalculationType
        from ledgercore.modules.fees.service import FeeService
        from ledgercore.shared.money import Money

        service = FeeService(session, test_settings)
        service.create_rule(
            organization_id=tenant["organization_id"],
            code="CAPPED",
            name="Capped",
            currency="BRL",
            calculation_type=FeeCalculationType.PERCENTAGE,
            percentage_rate=Decimal("0.10"),
            maximum_fee=Decimal("25.00"),
        )
        session.flush()
        quote = service.quote(
            organization_id=tenant["organization_id"],
            currency="BRL",
            amount=Money(Decimal("10000.00"), "BRL"),
            transaction_type="INTERNAL_TRANSFER",
        )
        assert quote is not None and quote.fee.amount == Decimal("25.00")

    def test_tiered_fee(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.fees.models import FeeCalculationType
        from ledgercore.modules.fees.service import FeeService
        from ledgercore.shared.money import Money

        service = FeeService(session, test_settings)
        service.create_rule(
            organization_id=tenant["organization_id"],
            code="TIERED",
            name="Tiered",
            currency="BRL",
            calculation_type=FeeCalculationType.TIERED,
            tiers=[
                {"up_to": "1000", "rate": "0.01"},
                {"up_to": None, "rate": "0.005"},
            ],
        )
        session.flush()
        small = service.quote(
            organization_id=tenant["organization_id"],
            currency="BRL",
            amount=Money(Decimal("500.00"), "BRL"),
            transaction_type="INTERNAL_TRANSFER",
        )
        large = service.quote(
            organization_id=tenant["organization_id"],
            currency="BRL",
            amount=Money(Decimal("2000.00"), "BRL"),
            transaction_type="INTERNAL_TRANSFER",
        )
        assert small is not None and small.fee.amount == Decimal("5.00")
        assert large is not None and large.fee.amount == Decimal("10.00")

    def test_version_pinning_preserves_history(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.fees.models import FeeCalculationType
        from ledgercore.modules.fees.service import FeeService
        from ledgercore.shared.money import Money

        service = FeeService(session, test_settings)
        rule = service.create_rule(
            organization_id=tenant["organization_id"],
            code="VERSIONED",
            name="Versioned",
            currency="BRL",
            calculation_type=FeeCalculationType.FIXED,
            fixed_amount=Decimal("1.00"),
        )
        session.flush()
        old_quote = service.quote(
            organization_id=tenant["organization_id"],
            currency="BRL",
            amount=Money(Decimal("100.00"), "BRL"),
            transaction_type="INTERNAL_TRANSFER",
        )
        assert old_quote is not None
        assessment = service.assess(
            quote=old_quote,
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            transaction_id=None,
            base_amount=Money(Decimal("100.00"), "BRL"),
        )
        session.flush()

        service.add_version(rule_id=rule.id, fixed_amount=Decimal("9.99"))
        session.flush()

        new_quote = service.quote(
            organization_id=tenant["organization_id"],
            currency="BRL",
            amount=Money(Decimal("100.00"), "BRL"),
            transaction_type="INTERNAL_TRANSFER",
        )
        assert new_quote is not None and new_quote.fee.amount == Decimal("9.99")
        assert assessment.rule_version == 1, "historical assessment must keep its version"
        assert assessment.fee_amount == Decimal("1.00")

    def test_exemption_waives_fee(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.fees.models import FeeCalculationType, FeeExemption
        from ledgercore.modules.fees.service import FeeService
        from ledgercore.shared.database.base import utcnow
        from ledgercore.shared.money import Money

        service = FeeService(session, test_settings)
        rule = service.create_rule(
            organization_id=tenant["organization_id"],
            code="EXEMPTED",
            name="Exempted",
            currency="BRL",
            calculation_type=FeeCalculationType.FIXED,
            fixed_amount=Decimal("5.00"),
        )
        session.flush()
        session.add(
            FeeExemption(
                organization_id=tenant["organization_id"],
                fee_rule_id=rule.id,
                account_id=tenant["alice"].id,
                reason="vip customer",
                effective_from=utcnow(),
                is_active=True,
            )
        )
        session.flush()
        quote = service.quote(
            organization_id=tenant["organization_id"],
            currency="BRL",
            amount=Money(Decimal("100.00"), "BRL"),
            transaction_type="INTERNAL_TRANSFER",
            account_id=tenant["alice"].id,
        )
        assert quote is not None and quote.waived is True
        assert quote.fee.amount == Decimal("0.00")

    def test_negative_base_rejected(self, tenant, session, test_settings) -> None:
        from ledgercore.modules.fees.models import FeeCalculationType
        from ledgercore.modules.fees.service import FeeService
        from ledgercore.shared.money import Money

        service = FeeService(session, test_settings)
        rule = service.create_rule(
            organization_id=tenant["organization_id"],
            code="NEG",
            name="Neg",
            currency="BRL",
            calculation_type=FeeCalculationType.PERCENTAGE,
            percentage_rate=Decimal("0.01"),
        )
        session.flush()
        version = service.current_version(rule)
        with pytest.raises(ValidationError, match="negative"):
            service.calculate(version, Money(Decimal("-1.00"), "BRL"))
