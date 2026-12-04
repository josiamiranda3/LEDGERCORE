"""Outbox and inbox persistence."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from ledgercore.shared.database.base import JSONType, TimestampMixin, TZDateTime, UUIDPrimaryKeyMixin
from ledgercore.shared.database.orm import Base
from ledgercore.shared.domain import StrEnum


class EventStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    DEAD_LETTER = "DEAD_LETTER"


class OutboxEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Durable record of a domain event, written with the business change."""

    __tablename__ = "outbox_events"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    aggregate_type: Mapped[str] = mapped_column(String(60), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    headers: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=EventStatus.PENDING.value)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=8)
    available_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    published_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    causation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    deduplication_key: Mapped[str | None] = mapped_column(String(160), nullable=True, unique=True)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','PROCESSING','PUBLISHED','FAILED','DEAD_LETTER')",
            name="outbox_status_valid",
        ),
        CheckConstraint("attempts >= 0", name="outbox_attempts_non_negative"),
        CheckConstraint("max_attempts > 0", name="outbox_max_attempts_positive"),
        Index("ix_outbox_pending", "status", "available_at", "sequence"),
        Index("ix_outbox_aggregate", "aggregate_type", "aggregate_id"),
    )


class InboxEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Consumer-side deduplication: one row per (consumer, event)."""

    __tablename__ = "inbox_events"

    consumer: Mapped[str] = mapped_column(String(80), nullable=False)
    event_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    organization_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    processed_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    processing_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False, default="PROCESSED")
    error: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    __table_args__ = (
        UniqueConstraint("consumer", "event_id", name="uq_inbox_consumer_event"),
        Index("ix_inbox_event", "event_id"),
    )


class DeadLetterEvent(UUIDPrimaryKeyMixin, Base):
    """Events that exhausted their retry budget, kept for manual replay."""

    __tablename__ = "dead_letter_events"

    outbox_event_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, unique=True)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(60), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    dead_lettered_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    replayed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    resolved: Mapped[bool] = mapped_column(nullable=False, default=False)

    __table_args__ = (Index("ix_dead_letter_unresolved", "resolved", "dead_lettered_at"),)
