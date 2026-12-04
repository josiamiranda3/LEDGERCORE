"""Limit models: rule definitions and rolling usage counters."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from ledgercore.shared.database.base import JSONType, TimestampMixin, TZDateTime, UUIDPrimaryKeyMixin
from ledgercore.shared.database.orm import Base
from ledgercore.shared.domain import StrEnum


class LimitScope(StrEnum):
    ACCOUNT = "ACCOUNT"
    PRODUCT = "PRODUCT"
    ORGANIZATION = "ORGANIZATION"
    MEMBERSHIP = "MEMBERSHIP"


class LimitWindow(StrEnum):
    PER_TRANSACTION = "PER_TRANSACTION"
    DAILY = "DAILY"
    MONTHLY = "MONTHLY"
    TOTAL = "TOTAL"


class TransactionLimit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A configured cap. ``max_amount`` is minor-unit-free NUMERIC for exactness."""

    __tablename__ = "transaction_limits"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scope: Mapped[str] = mapped_column(String(20), nullable=False, default=LimitScope.ACCOUNT.value)
    scope_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    limit_window: Mapped[str] = mapped_column("limit_window", String(20), nullable=False)
    max_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    max_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    transaction_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    description: Mapped[str | None] = mapped_column(String(300), nullable=True)
    effective_from: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    effective_until: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)

    __table_args__ = (
        CheckConstraint("scope IN ('ACCOUNT','PRODUCT','ORGANIZATION','MEMBERSHIP')", name="limit_scope_valid"),
        CheckConstraint(
            "limit_window IN ('PER_TRANSACTION','DAILY','MONTHLY','TOTAL')", name="limit_window_valid"
        ),
        CheckConstraint("max_amount > 0", name="limit_max_amount_positive"),
        CheckConstraint("max_count IS NULL OR max_count > 0", name="limit_max_count_positive"),
        UniqueConstraint(
            "organization_id",
            "scope",
            "scope_id",
            "currency",
            "limit_window",
            "transaction_type",
            name="uq_limit_definition",
        ),
        Index("ix_limits_lookup", "organization_id", "scope", "scope_id", "is_active"),
    )


class LimitUsage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Rolling counter per (limit scope, period). Updated inside the transfer txn."""

    __tablename__ = "limit_usage"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    limit_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transaction_limits.id", ondelete="CASCADE"), nullable=False
    )
    scope_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    period_key: Mapped[str] = mapped_column(String(20), nullable=False)
    used_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    used_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    period_start: Mapped[date] = mapped_column(nullable=False)
    period_end: Mapped[date] = mapped_column(nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("limit_id", "period_key", name="uq_limit_usage_period"),
        CheckConstraint("used_amount >= 0", name="limit_usage_amount_non_negative"),
        CheckConstraint("used_count >= 0", name="limit_usage_count_non_negative"),
    )

