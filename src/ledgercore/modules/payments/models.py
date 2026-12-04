"""Payment persistence: orders, attempts, refunds, providers and webhooks."""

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
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ledgercore.shared.database.base import JSONType, TimestampMixin, TZDateTime, UUIDPrimaryKeyMixin
from ledgercore.shared.database.orm import Base
from ledgercore.shared.domain import StrEnum


class PaymentStatus(StrEnum):
    CREATED = "CREATED"
    AUTHORIZING = "AUTHORIZING"
    AUTHORIZED = "AUTHORIZED"
    CAPTURING = "CAPTURING"
    CAPTURED = "CAPTURED"
    SETTLING = "SETTLING"
    SETTLED = "SETTLED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED"
    REFUNDED = "REFUNDED"
    EXPIRED = "EXPIRED"


PAYMENT_TRANSITIONS: dict[str, frozenset[str]] = {
    PaymentStatus.CREATED.value: frozenset(
        {PaymentStatus.AUTHORIZING.value, PaymentStatus.CANCELLED.value, PaymentStatus.FAILED.value}
    ),
    PaymentStatus.AUTHORIZING.value: frozenset(
        {
            PaymentStatus.AUTHORIZED.value,
            PaymentStatus.REJECTED.value,
            PaymentStatus.FAILED.value,
            PaymentStatus.CANCELLED.value,
        }
    ),
    PaymentStatus.AUTHORIZED.value: frozenset(
        {PaymentStatus.CAPTURING.value, PaymentStatus.CANCELLED.value, PaymentStatus.EXPIRED.value}
    ),
    PaymentStatus.CAPTURING.value: frozenset(
        {PaymentStatus.CAPTURED.value, PaymentStatus.FAILED.value}
    ),
    PaymentStatus.CAPTURED.value: frozenset(
        {
            PaymentStatus.SETTLING.value,
            PaymentStatus.PARTIALLY_REFUNDED.value,
            PaymentStatus.REFUNDED.value,
        }
    ),
    PaymentStatus.SETTLING.value: frozenset({PaymentStatus.SETTLED.value, PaymentStatus.FAILED.value}),
    PaymentStatus.SETTLED.value: frozenset(
        {PaymentStatus.PARTIALLY_REFUNDED.value, PaymentStatus.REFUNDED.value}
    ),
    PaymentStatus.PARTIALLY_REFUNDED.value: frozenset({PaymentStatus.REFUNDED.value}),
    PaymentStatus.REJECTED.value: frozenset(),
    PaymentStatus.FAILED.value: frozenset(),
    PaymentStatus.CANCELLED.value: frozenset(),
    PaymentStatus.REFUNDED.value: frozenset(),
    PaymentStatus.EXPIRED.value: frozenset(),
}


class RefundStatus(StrEnum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ProviderConfig(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Configuration of a (simulated) payment provider."""

    __tablename__ = "provider_configs"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True
    )
    code: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    provider_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)
    supports_partial_refund: Mapped[bool] = mapped_column(nullable=False, default=True)
    supports_capture: Mapped[bool] = mapped_column(nullable=False, default=True)
    supports_cancel: Mapped[bool] = mapped_column(nullable=False, default=True)
    timeout_seconds: Mapped[Decimal] = mapped_column(Numeric(8, 3, asdecimal=True), nullable=False, default=Decimal("5.0"))
    failure_rate: Mapped[Decimal] = mapped_column(Numeric(5, 4, asdecimal=True), nullable=False, default=Decimal("0"))
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    webhook_secret: Mapped[str] = mapped_column(String(120), nullable=False)
    supported_currencies: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    config: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)

    __table_args__ = (
        CheckConstraint("failure_rate >= 0 AND failure_rate <= 1", name="provider_failure_rate_range"),
        CheckConstraint("timeout_seconds > 0", name="provider_timeout_positive"),
    )


class PaymentOrder(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A payment intent with its own lifecycle, distinct from a transaction."""

    __tablename__ = "payment_orders"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    reference: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    external_reference: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default=PaymentStatus.CREATED.value, index=True
    )

    source_account_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    destination_account_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=True
    )
    provider_code: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, index=True)
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    net_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    refunded_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))

    transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    journal_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    settlement_journal_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)

    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    authorized_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    captured_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)

    attempts: Mapped[list[PaymentAttempt]] = relationship(
        back_populates="payment", cascade="all, delete-orphan", passive_deletes=True,
        order_by="PaymentAttempt.attempt_number",
    )
    refunds: Mapped[list[Refund]] = relationship(
        back_populates="payment", cascade="all, delete-orphan", passive_deletes=True
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('CREATED','AUTHORIZING','AUTHORIZED','CAPTURING','CAPTURED','SETTLING',"
            "'SETTLED','REJECTED','FAILED','CANCELLED','PARTIALLY_REFUNDED','REFUNDED','EXPIRED')",
            name="payment_status_valid",
        ),
        CheckConstraint("amount > 0", name="payment_amount_positive"),
        CheckConstraint("fee_amount >= 0", name="payment_fee_non_negative"),
        CheckConstraint("refunded_amount >= 0", name="payment_refunded_non_negative"),
        CheckConstraint("refunded_amount <= amount", name="payment_refunded_within_amount"),
        CheckConstraint("attempt_count >= 0", name="payment_attempt_count_non_negative"),
        UniqueConstraint("organization_id", "idempotency_key", name="uq_payment_org_idempotency"),
        Index("ix_payments_org_status_created", "organization_id", "status", "created_at"),
    )

    @property
    def refundable_amount(self) -> Decimal:
        return Decimal(self.amount) - Decimal(self.refunded_amount)


class PaymentAttempt(UUIDPrimaryKeyMixin, Base):
    """One call to a provider. Retries create new attempts, never overwrite."""

    __tablename__ = "payment_attempts"

    payment_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("payment_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    operation: Mapped[str] = mapped_column(String(30), nullable=False)
    provider_code: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    request_payload: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    response_payload: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    provider_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    timed_out: Mapped[bool] = mapped_column(nullable=False, default=False)
    started_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    payment: Mapped[PaymentOrder] = relationship(back_populates="attempts")

    __table_args__ = (
        UniqueConstraint("payment_id", "attempt_number", "operation", name="uq_payment_attempt_number"),
        CheckConstraint("attempt_number > 0", name="payment_attempt_positive"),
    )


class Refund(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A full or partial refund against a settled/captured payment."""

    __tablename__ = "refunds"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    payment_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("payment_orders.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    reference: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=RefundStatus.PENDING.value)
    reason: Mapped[str | None] = mapped_column(String(400), nullable=True)
    provider_refund_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    journal_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(400), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)

    payment: Mapped[PaymentOrder] = relationship(back_populates="refunds")

    __table_args__ = (
        CheckConstraint("amount > 0", name="refund_amount_positive"),
        CheckConstraint("status IN ('PENDING','COMPLETED','FAILED')", name="refund_status_valid"),
        UniqueConstraint("organization_id", "idempotency_key", name="uq_refund_org_idempotency"),
    )


class WebhookEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Inbound webhook, deduplicated by ``(provider_code, external_event_id)``."""

    __tablename__ = "webhook_events"

    provider_code: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    external_event_id: Mapped[str] = mapped_column(String(160), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONType, nullable=False)
    signature: Mapped[str | None] = mapped_column(String(300), nullable=True)
    signature_valid: Mapped[bool] = mapped_column(nullable=False, default=False)
    processed: Mapped[bool] = mapped_column(nullable=False, default=False)
    processed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    processing_error: Mapped[str | None] = mapped_column(String(600), nullable=True)
    duplicate_of_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    received_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    delivery_attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    __table_args__ = (
        UniqueConstraint("provider_code", "external_event_id", name="uq_webhook_event"),
        Index("ix_webhooks_unprocessed", "processed", "received_at"),
    )
