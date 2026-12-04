"""Reservation persistence.

A reservation is *operational* state, not an accounting entry: it holds value
so it cannot be spent twice, but nothing is posted to the ledger until the
reservation is confirmed (which triggers the real journal) or released.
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
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ledgercore.shared.database.base import JSONType, TimestampMixin, TZDateTime, UUIDPrimaryKeyMixin
from ledgercore.shared.database.orm import Base
from ledgercore.shared.domain import StrEnum


class ReservationStatus(StrEnum):
    ACTIVE = "ACTIVE"
    CONFIRMED = "CONFIRMED"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"

    @classmethod
    def terminal(cls) -> tuple[str, ...]:
        return (cls.CONFIRMED.value, cls.RELEASED.value, cls.EXPIRED.value, cls.CANCELLED.value)


class Reservation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A hold of ``amount`` on an account's available balance."""

    __tablename__ = "reservations"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    reference: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ReservationStatus.ACTIVE.value, index=True
    )
    purpose: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reference_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    reference_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    expired_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    release_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)

    events: Mapped[list[ReservationEvent]] = relationship(
        back_populates="reservation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="ReservationEvent.sequence",
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('ACTIVE','CONFIRMED','RELEASED','EXPIRED','CANCELLED')",
            name="reservation_status_valid",
        ),
        CheckConstraint("amount > 0", name="reservation_amount_positive"),
        CheckConstraint(
            "status <> 'ACTIVE' OR confirmed_at IS NULL", name="reservation_active_not_confirmed"
        ),
        Index("ix_reservations_account_status", "account_id", "status"),
        Index("ix_reservations_expiring", "status", "expires_at"),
        # One live reservation per external reference prevents double-holding
        # when the same intent is retried.
        UniqueConstraint(
            "organization_id", "reference_type", "reference_id", name="uq_reservation_reference"
        ),
    )


class ReservationEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only reservation lifecycle trail."""

    __tablename__ = "reservation_events"

    reservation_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("reservations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)

    reservation: Mapped[Reservation] = relationship(back_populates="events")

    __table_args__ = (UniqueConstraint("reservation_id", "sequence", name="uq_reservation_event_seq"),)
