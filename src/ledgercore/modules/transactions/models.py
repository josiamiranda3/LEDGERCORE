"""Transaction models and the state machine that governs their lifecycle.

States and legal transitions (``ALLOWED_TRANSITIONS``) are enforced in the
service layer and mirrored by a database CHECK on the status column. A posted
transaction can never return to a pre-posting state: the only forward paths
from ``COMPLETED`` are the reversal states.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ledgercore.shared.database.base import JSONType, TimestampMixin, TZDateTime, UUIDPrimaryKeyMixin
from ledgercore.shared.database.orm import Base
from ledgercore.shared.domain import StrEnum


class TransactionStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    PARTIALLY_REVERSED = "PARTIALLY_REVERSED"
    REVERSED = "REVERSED"


class TransactionType(StrEnum):
    TRANSFER = "TRANSFER"
    INTERNAL_TRANSFER = "INTERNAL_TRANSFER"
    EXTERNAL_TRANSFER = "EXTERNAL_TRANSFER"
    DEPOSIT = "DEPOSIT"
    WITHDRAWAL = "WITHDRAWAL"
    PAYMENT = "PAYMENT"
    REFUND = "REFUND"
    FX_CONVERSION = "FX_CONVERSION"
    FEE = "FEE"
    ADJUSTMENT = "ADJUSTMENT"
    REVERSAL = "REVERSAL"
    BATCH = "BATCH"


#: Legal state transitions. Anything not listed here is a programming error
#: and is rejected with ``InvalidStateTransitionError``.
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    TransactionStatus.PENDING.value: frozenset(
        {
            TransactionStatus.PROCESSING.value,
            TransactionStatus.FAILED.value,
            TransactionStatus.CANCELLED.value,
        }
    ),
    TransactionStatus.PROCESSING.value: frozenset(
        {
            TransactionStatus.COMPLETED.value,
            TransactionStatus.FAILED.value,
            TransactionStatus.CANCELLED.value,
        }
    ),
    TransactionStatus.COMPLETED.value: frozenset(
        {
            TransactionStatus.PARTIALLY_REVERSED.value,
            TransactionStatus.REVERSED.value,
        }
    ),
    TransactionStatus.PARTIALLY_REVERSED.value: frozenset({TransactionStatus.REVERSED.value}),
    TransactionStatus.FAILED.value: frozenset(),
    TransactionStatus.CANCELLED.value: frozenset(),
    TransactionStatus.REVERSED.value: frozenset(),
}

TERMINAL_STATUSES = frozenset(
    {
        TransactionStatus.FAILED.value,
        TransactionStatus.CANCELLED.value,
        TransactionStatus.REVERSED.value,
    }
)

SETTLED_STATUSES = frozenset(
    {
        TransactionStatus.COMPLETED.value,
        TransactionStatus.PARTIALLY_REVERSED.value,
        TransactionStatus.REVERSED.value,
    }
)


class Transaction(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A business-level money movement, linked 1:1 to its ledger journal."""

    __tablename__ = "transactions"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    reference: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    transaction_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default=TransactionStatus.PENDING.value, index=True
    )

    source_account_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    destination_account_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=True, index=True
    )

    amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, index=True)
    functional_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    functional_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BRL")
    exchange_rate: Mapped[Decimal] = mapped_column(Numeric(38, 18, asdecimal=True), nullable=False, default=Decimal(1))
    destination_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    destination_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    net_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)

    journal_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("journals.id", ondelete="RESTRICT"), nullable=True
    )
    reversal_journal_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    reversed_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    reversal_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    original_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True, index=True
    )

    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)

    scheduled_for: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True, index=True)
    recurrence_rule: Mapped[str | None] = mapped_column(String(120), nullable=True)
    parent_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)

    completed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True, index=True)
    failed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    reversed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    risk_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    risk_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)

    events: Mapped[list[TransactionEvent]] = relationship(
        back_populates="transaction",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="TransactionEvent.sequence",
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','PROCESSING','COMPLETED','FAILED','CANCELLED','PARTIALLY_REVERSED','REVERSED')",
            name="transaction_status_valid",
        ),
        CheckConstraint(
            "transaction_type IN ('TRANSFER','INTERNAL_TRANSFER','EXTERNAL_TRANSFER','DEPOSIT',"
            "'WITHDRAWAL','PAYMENT','REFUND','FX_CONVERSION','FEE','ADJUSTMENT','REVERSAL','BATCH')",
            name="transaction_type_valid",
        ),
        CheckConstraint("amount > 0", name="transaction_amount_positive"),
        CheckConstraint("fee_amount >= 0", name="transaction_fee_non_negative"),
        CheckConstraint("reversed_amount >= 0", name="transaction_reversed_non_negative"),
        CheckConstraint(
            "reversed_amount <= amount", name="transaction_reversed_within_amount"
        ),
        CheckConstraint("reversal_count >= 0", name="transaction_reversal_count_non_negative"),
        CheckConstraint("risk_score IS NULL OR (risk_score >= 0 AND risk_score <= 100)", name="risk_score_range"),
        CheckConstraint(
            "(source_account_id IS NOT NULL OR destination_account_id IS NOT NULL)",
            name="transaction_requires_account",
        ),
        CheckConstraint(
            "source_account_id IS NULL OR destination_account_id IS NULL OR source_account_id <> destination_account_id",
            name="transaction_distinct_accounts",
        ),
        UniqueConstraint("organization_id", "idempotency_key", name="uq_transaction_org_idempotency"),
        Index("ix_transactions_org_status_created", "organization_id", "status", "created_at"),
        Index("ix_transactions_org_type_created", "organization_id", "transaction_type", "created_at"),
        # Partial index over completed transactions, created by migration
        # 0002_ledger_guards; declared here so `alembic check` stays clean.
        Index(
            "ix_transactions_org_completed",
            "organization_id",
            text("completed_at DESC"),
            postgresql_where=text("status = 'COMPLETED'"),
        ),
    )

    @property
    def is_settled(self) -> bool:
        return self.status in SETTLED_STATUSES

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


class TransactionEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only lifecycle events, including the machine-readable reason."""

    __tablename__ = "transaction_events"

    transaction_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(60), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_status: Mapped[str] = mapped_column(String(24), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(400), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    payload: Mapped[dict | None] = mapped_column(JSONType, nullable=True)

    transaction: Mapped[Transaction] = relationship(back_populates="events")

    __table_args__ = (
        UniqueConstraint("transaction_id", "sequence", name="uq_transaction_event_sequence"),
        CheckConstraint("sequence > 0", name="transaction_event_sequence_positive"),
    )
