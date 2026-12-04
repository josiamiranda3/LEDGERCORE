"""Currency metadata and foreign-exchange rate persistence."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ledgercore.shared.database.base import (
    JSONType,
    TimestampMixin,
    TZDateTime,
    UUIDPrimaryKeyMixin,
)
from ledgercore.shared.database.orm import Base
from ledgercore.shared.domain import StrEnum


class RateSourceType(StrEnum):
    MANUAL = "MANUAL"
    SIMULATED = "SIMULATED"
    PROVIDER = "PROVIDER"
    CENTRAL_BANK = "CENTRAL_BANK"


class Currency(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """ISO-4217 metadata: the authority for a currency's decimal exponent."""

    __tablename__ = "currencies"

    code: Mapped[str] = mapped_column(String(3), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    numeric_code: Mapped[str | None] = mapped_column(String(3), nullable=True)
    exponent: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    symbol: Mapped[str | None] = mapped_column(String(8), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_functional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_crypto_like: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)

    __table_args__ = (
        CheckConstraint("exponent >= 0 AND exponent <= 18", name="currency_exponent_range"),
        CheckConstraint("char_length(code) = 3", name="currency_code_len"),
        Index("ix_currencies_active", "is_active"),
    )


class ExchangeRateSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An origin of quotations (manual table, simulator, external feed)."""

    __tablename__ = "exchange_rate_sources"

    code: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    source_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=RateSourceType.SIMULATED.value
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    config: Mapped[dict | None] = mapped_column(JSONType, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "source_type IN ('MANUAL','SIMULATED','PROVIDER','CENTRAL_BANK')",
            name="rate_source_type_valid",
        ),
    )


class ExchangeRate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An immutable quotation between two currencies at an instant.

    ``rate`` expresses: 1 unit of ``base_currency`` = ``rate`` units of
    ``quote_currency``. Rows are append-only; a new quote creates a new row so
    historical conversions keep their exact applied rate (ADR-006).
    """

    __tablename__ = "exchange_rates"

    source_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("exchange_rate_sources.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    base_currency: Mapped[str] = mapped_column(
        String(3), ForeignKey("currencies.code", ondelete="RESTRICT"), nullable=False, index=True
    )
    quote_currency: Mapped[str] = mapped_column(
        String(3), ForeignKey("currencies.code", ondelete="RESTRICT"), nullable=False, index=True
    )
    rate: Mapped[Decimal] = mapped_column(Numeric(38, 18, asdecimal=True), nullable=False)
    inverse_rate: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True), nullable=True)
    bid: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True), nullable=True)
    ask: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True), nullable=True)
    spread_bps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quoted_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    valid_from: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    valid_until: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)

    source: Mapped[ExchangeRateSource] = relationship()

    __table_args__ = (
        CheckConstraint("rate > 0", name="exchange_rate_positive"),
        CheckConstraint("base_currency <> quote_currency", name="exchange_rate_distinct_currencies"),
        Index("ix_exchange_rates_pair_time", "base_currency", "quote_currency", "quoted_at"),
        UniqueConstraint(
            "source_id", "base_currency", "quote_currency", "quoted_at", name="uq_exchange_rate_point"
        ),
    )


class ExchangeQuote(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A time-boxed, priced quote that a conversion can later execute against."""

    __tablename__ = "exchange_quotes"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    rate_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("exchange_rates.id", ondelete="RESTRICT"), nullable=False
    )
    source_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    target_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    source_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    target_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    applied_rate: Mapped[Decimal] = mapped_column(Numeric(38, 18, asdecimal=True), nullable=False)
    spread_bps: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    fee_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    rounding_policy: Mapped[str] = mapped_column(String(20), nullable=False, default="HALF_UP")
    expires_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    consumed_by_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), nullable=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")

    __table_args__ = (
        CheckConstraint("source_amount > 0", name="quote_source_positive"),
        CheckConstraint("target_amount > 0", name="quote_target_positive"),
        CheckConstraint("status IN ('ACTIVE','CONSUMED','EXPIRED','CANCELLED')", name="quote_status_valid"),
        Index("ix_exchange_quotes_org_expiry", "organization_id", "expires_at"),
    )
