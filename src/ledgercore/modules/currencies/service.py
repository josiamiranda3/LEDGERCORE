"""Currency service: metadata, quotations, conversion arithmetic."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.currencies.models import (
    Currency,
    ExchangeQuote,
    ExchangeRate,
    ExchangeRateSource,
    RateSourceType,
)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.exceptions import NotFoundError, ValidationError
from ledgercore.shared.money import Money, currency_exponent, normalize_currency, quantize


@dataclass(frozen=True, slots=True)
class QuoteResult:
    quote: ExchangeQuote
    source_amount: Money
    target_amount: Money
    applied_rate: Decimal
    fee: Money
    rate_id: uuid.UUID
    source_code: str


class CurrencyService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ------------------------------------------------------------- currencies
    def get_currency_or_none(self, code: str) -> Currency | None:
        return self.session.execute(
            select(Currency).where(Currency.code == normalize_currency(code))
        ).scalar_one_or_none()

    def get_currency(self, code: str) -> Currency:
        currency = self.get_currency_or_none(code)
        if currency is None:
            raise NotFoundError(f"currency {code} is not registered")
        return currency

    def list_currencies(self, *, active_only: bool = True) -> list[Currency]:
        stmt = select(Currency).order_by(Currency.code)
        if active_only:
            stmt = stmt.where(Currency.is_active.is_(True))
        return list(self.session.execute(stmt).scalars())

    def create_currency(
        self,
        *,
        code: str,
        name: str,
        exponent: int | None = None,
        symbol: str | None = None,
        numeric_code: str | None = None,
        is_crypto_like: bool = False,
    ) -> Currency:
        normalized = normalize_currency(code)
        if self.get_currency_or_none(normalized) is not None:
            raise ValidationError(f"currency {normalized} already exists", code="currency_duplicate")
        currency = Currency(
            code=normalized,
            name=name,
            exponent=exponent if exponent is not None else currency_exponent(normalized),
            symbol=symbol,
            numeric_code=numeric_code,
            is_active=True,
            is_crypto_like=is_crypto_like,
        )
        self.session.add(currency)
        self.session.flush()
        return currency

    # ----------------------------------------------------------------- rates
    def get_source(self, code: str) -> ExchangeRateSource:
        source = self.session.execute(
            select(ExchangeRateSource).where(ExchangeRateSource.code == code)
        ).scalar_one_or_none()
        if source is None:
            raise NotFoundError(f"exchange rate source {code} is not registered")
        return source

    def latest_rate(
        self,
        base: str,
        quote: str,
        *,
        at=None,
        source_code: str | None = None,
    ) -> tuple[ExchangeRate, bool]:
        """Return the applicable rate and whether it was derived by inversion."""
        base = normalize_currency(base)
        quote = normalize_currency(quote)
        if base == quote:
            raise ValidationError(
                "a conversion requires two different currencies", code="same_currency_conversion"
            )
        moment = at or utcnow()

        def _query(b: str, q: str) -> ExchangeRate | None:
            stmt = (
                select(ExchangeRate)
                .where(
                    ExchangeRate.base_currency == b,
                    ExchangeRate.quote_currency == q,
                    ExchangeRate.is_active.is_(True),
                    ExchangeRate.valid_from <= moment,
                )
                .order_by(ExchangeRate.quoted_at.desc())
                .limit(1)
            )
            if source_code:
                stmt = stmt.join(
                    ExchangeRateSource, ExchangeRateSource.id == ExchangeRate.source_id
                ).where(ExchangeRateSource.code == source_code)
            return self.session.execute(stmt).scalar_one_or_none()

        direct = _query(base, quote)
        if direct is not None:
            return direct, False
        inverse = _query(quote, base)
        if inverse is not None:
            return inverse, True
        # Fall back to a functional-currency triangle (e.g. EUR->BRL->JPY).
        functional = self.settings.functional_currency
        if functional not in (base, quote):
            leg1 = _query(base, functional)
            leg2 = _query(functional, quote)
            if leg1 is not None and leg2 is not None:
                synthetic = ExchangeRate(
                    source_id=leg1.source_id,
                    base_currency=base,
                    quote_currency=quote,
                    rate=Decimal(leg1.rate) * Decimal(leg2.rate),
                    quoted_at=min(leg1.quoted_at, leg2.quoted_at),
                    valid_from=max(leg1.valid_from, leg2.valid_from),
                    valid_until=None,
                    is_active=True,
                    metadata_json={
                        "triangulated_via": functional,
                        "leg1_rate_id": str(leg1.id),
                        "leg2_rate_id": str(leg2.id),
                    },
                )
                return synthetic, False
        raise NotFoundError(
            f"no exchange rate available for {base}/{quote} at {moment.isoformat()}"
        )

    def record_rate(
        self,
        *,
        base: str,
        quote: str,
        rate: Decimal,
        source_code: str = "manual",
        spread_bps: int = 0,
        quoted_at=None,
        valid_until=None,
    ) -> ExchangeRate:
        base = normalize_currency(base)
        quote = normalize_currency(quote)
        if base == quote:
            raise ValidationError("rate pair must use two different currencies", code="same_currency_rate")
        if rate <= 0:
            raise ValidationError("exchange rate must be positive", code="rate_not_positive")
        source = self.get_source(source_code)
        moment = quoted_at or utcnow()
        record = ExchangeRate(
            source_id=source.id,
            base_currency=base,
            quote_currency=quote,
            rate=Decimal(rate),
            inverse_rate=(Decimal(1) / Decimal(rate)).quantize(Decimal("0.000000000000000001")),
            spread_bps=spread_bps,
            quoted_at=moment,
            valid_from=moment,
            valid_until=valid_until,
            is_active=True,
        )
        self.session.add(record)
        self.session.flush()
        return record

    def rate_history(
        self, base: str, quote: str, *, limit: int = 100
    ) -> list[ExchangeRate]:
        return list(
            self.session.execute(
                select(ExchangeRate)
                .where(
                    ExchangeRate.base_currency == normalize_currency(base),
                    ExchangeRate.quote_currency == normalize_currency(quote),
                )
                .order_by(ExchangeRate.quoted_at.desc())
                .limit(limit)
            ).scalars()
        )

    # ---------------------------------------------------------------- quotes
    def create_quote(
        self,
        *,
        organization_id: uuid.UUID,
        source_currency: str,
        target_currency: str,
        source_amount: Decimal,
        ttl_seconds: int = 120,
        spread_bps: int | None = None,
        fee_rate: Decimal | None = None,
        source_code: str | None = None,
    ) -> QuoteResult:
        source_currency = normalize_currency(source_currency)
        target_currency = normalize_currency(target_currency)
        self.get_currency(source_currency)
        self.get_currency(target_currency)

        source_money = Money(quantize(Decimal(source_amount), source_currency), source_currency)
        if not source_money.is_positive():
            raise ValidationError("quote amount must be positive", code="amount_not_positive")

        rate_record, inverted = self.latest_rate(source_currency, target_currency, source_code=source_code)
        effective_rate = (
            (Decimal(1) / Decimal(rate_record.rate)) if inverted else Decimal(rate_record.rate)
        )
        applied_spread = spread_bps if spread_bps is not None else (rate_record.spread_bps or 0)
        # A positive spread widens the rate against the customer.
        effective_rate = effective_rate * (Decimal(1) - Decimal(applied_spread) / Decimal(10000))
        if effective_rate <= 0:
            raise ValidationError("computed rate is not positive", code="rate_not_positive")

        gross_target = quantize(source_money.amount * effective_rate, target_currency)
        if gross_target <= 0:
            raise ValidationError(
                "conversion amount is too small for the target currency precision",
                code="conversion_amount_too_small",
            )
        rate_vig = Decimal(fee_rate) if fee_rate is not None else Decimal(0)
        fee_amount = quantize(gross_target * rate_vig, target_currency)
        target_net = gross_target - fee_amount
        if target_net <= 0:
            raise ValidationError("fee consumes the whole converted amount", code="fee_consumes_amount")

        now = utcnow()
        quote = ExchangeQuote(
            organization_id=organization_id,
            rate_id=rate_record.id if rate_record.id else uuid.uuid4(),
            source_currency=source_currency,
            target_currency=target_currency,
            source_amount=source_money.amount,
            target_amount=target_net,
            applied_rate=effective_rate,
            spread_bps=applied_spread,
            fee_amount=fee_amount,
            fee_currency=target_currency,
            rounding_policy="HALF_UP",
            expires_at=now + timedelta(seconds=ttl_seconds),
            status="ACTIVE",
        )
        self.session.add(quote)
        self.session.flush()
        return QuoteResult(
            quote=quote,
            source_amount=source_money,
            target_amount=Money(target_net, target_currency),
            applied_rate=effective_rate,
            fee=Money(fee_amount, target_currency),
            rate_id=quote.rate_id,
            source_code=source_code or "manual",
        )

    def get_quote(self, quote_id: uuid.UUID, organization_id: uuid.UUID) -> ExchangeQuote:
        quote = self.session.get(ExchangeQuote, quote_id)
        if quote is None or quote.organization_id != organization_id:
            raise NotFoundError(f"exchange quote {quote_id} not found")
        return quote

    def consume_quote(
        self, quote: ExchangeQuote, transaction_id: uuid.UUID
    ) -> ExchangeQuote:
        if quote.status != "ACTIVE":
            raise ValidationError(
                f"quote is {quote.status}", code="quote_not_usable", details={"status": quote.status}
            )
        if quote.expires_at <= utcnow():
            quote.status = "EXPIRED"
            self.session.flush()
            raise ValidationError("quote has expired", code="quote_expired")
        quote.status = "CONSUMED"
        quote.consumed_at = utcnow()
        quote.consumed_by_transaction_id = transaction_id
        self.session.flush()
        return quote

    def seed_default_currencies(self) -> list[Currency]:
        defaults = [
            ("BRL", "Brazilian Real", 2, "R$", "986", True),
            ("USD", "US Dollar", 2, "$", "840", False),
            ("EUR", "Euro", 2, "â‚¬", "978", False),
            ("GBP", "Pound Sterling", 2, "Â£", "826", False),
            ("JPY", "Japanese Yen", 0, "Â¥", "392", False),
            ("CHF", "Swiss Franc", 2, "CHF", "756", False),
            ("KWD", "Kuwaiti Dinar", 3, "KD", "414", False),
            ("BTC", "Bitcoin (simulated)", 8, "â‚¿", None, True),
        ]
        created: list[Currency] = []
        for code, name, exponent, symbol, numeric, functional in defaults:
            existing = self.get_currency_or_none(code)
            if existing is None:
                currency = Currency(
                    code=code,
                    name=name,
                    exponent=exponent,
                    symbol=symbol,
                    numeric_code=numeric,
                    is_active=True,
                    is_functional=functional,
                    is_crypto_like=code in ("BTC",),
                )
                self.session.add(currency)
                created.append(currency)
            else:
                created.append(existing)
        self.session.flush()
        return created

    def seed_default_sources(self) -> list[ExchangeRateSource]:
        defaults = [
            ("manual", "Manual Table", RateSourceType.MANUAL, 10),
            ("simulator", "Built-in Simulator", RateSourceType.SIMULATED, 20),
            ("central_bank", "Central Bank Feed (simulated)", RateSourceType.CENTRAL_BANK, 30),
        ]
        created: list[ExchangeRateSource] = []
        for code, name, kind, priority in defaults:
            existing = self.session.execute(
                select(ExchangeRateSource).where(ExchangeRateSource.code == code)
            ).scalar_one_or_none()
            if existing is None:
                source = ExchangeRateSource(
                    code=code, name=name, source_type=kind.value, priority=priority, is_active=True
                )
                self.session.add(source)
                created.append(source)
            else:
                created.append(existing)
        self.session.flush()
        return created

    def seed_default_rates(self) -> list[ExchangeRate]:
        """Deterministic simulated rates, anchored on the functional currency."""
        pairs = [
            ("USD", "BRL", Decimal("5.4200")),
            ("EUR", "BRL", Decimal("5.8800")),
            ("GBP", "BRL", Decimal("6.9100")),
            ("JPY", "BRL", Decimal("0.035800")),
            ("CHF", "BRL", Decimal("6.1200")),
            ("KWD", "BRL", Decimal("17.6400")),
            ("BTC", "BRL", Decimal("312500.00000000")),
        ]
        created: list[ExchangeRate] = []
        for base, quote, rate in pairs:
            existing = self.session.execute(
                select(ExchangeRate).where(
                    ExchangeRate.base_currency == base, ExchangeRate.quote_currency == quote
                )
            ).scalars().first()
            if existing is None:
                created.append(self.record_rate(base=base, quote=quote, rate=rate, source_code="simulator"))
        return created

