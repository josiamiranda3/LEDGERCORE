"""Balance projection models."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Numeric,
    String,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from ledgercore.shared.database.base import JSONType, TimestampMixin, TZDateTime
from ledgercore.shared.database.orm import Base


class CustomerBalance(TimestampMixin, Base):
    """Current projection of a customer account's funds.

    * ``ledger_balance`` — mirror of the ledger natural balance (source of truth).
    * ``reserved_amount`` — held by active reservations (not spendable).
    * ``blocked_amount`` — administratively blocked (judicial hold, fraud).
    * ``pending_amount`` — incoming value not yet settled.
    * ``available_balance`` — ledger − reserved − blocked (never negative).

    The check constraint ``available = ledger - reserved - blocked`` is
    enforced by the database so the projection can never drift silently.
    """

    __tablename__ = "customer_balances"

    account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    ledger_balance: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    reserved_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    blocked_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    pending_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    available_balance: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_entry_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    reconciled_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    drift_detected_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    drift_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)

    __table_args__ = (
        CheckConstraint("ledger_balance >= 0", name="customer_ledger_balance_non_negative"),
        CheckConstraint("reserved_amount >= 0", name="customer_reserved_non_negative"),
        CheckConstraint("blocked_amount >= 0", name="customer_blocked_non_negative"),
        CheckConstraint("pending_amount >= 0", name="customer_pending_non_negative"),
        CheckConstraint(
            "available_balance = ledger_balance - reserved_amount - blocked_amount",
            name="customer_available_consistent",
        ),
        Index("ix_customer_balances_org_currency", "organization_id", "currency"),
    )


class BalanceHistory(Base):
    """Append-only trail of balance movements, one row per business effect."""

    __tablename__ = "balance_history"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    change_type: Mapped[str] = mapped_column(String(40), nullable=False)
    ledger_delta: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    reserved_delta: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    blocked_delta: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    ledger_balance_after: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    available_balance_after: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    reference_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    reference_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    journal_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    description: Mapped[str | None] = mapped_column(String(400), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSONType, nullable=True)

    __table_args__ = (Index("ix_balance_history_account_time", "account_id", "occurred_at"),)
