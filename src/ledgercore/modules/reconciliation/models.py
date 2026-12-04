"""Reconciliation persistence."""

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


class ReconciliationSource(StrEnum):
    PAYMENT_PROVIDER = "PAYMENT_PROVIDER"
    CSV_FILE = "CSV_FILE"
    JSON_FILE = "JSON_FILE"
    INTERNAL_LEDGER = "INTERNAL_LEDGER"
    SETTLEMENT_FILE = "SETTLEMENT_FILE"


class ReconciliationStrategy(StrEnum):
    EXTERNAL_ID = "EXTERNAL_ID"
    EXTERNAL_ID_THEN_AMOUNT = "EXTERNAL_ID_THEN_AMOUNT"
    FUZZY = "FUZZY"


class ReconciliationRunStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ReconciliationItemStatus(StrEnum):
    MATCHED = "MATCHED"
    MISMATCHED = "MISMATCHED"
    MISSING_INTERNAL = "MISSING_INTERNAL"
    MISSING_EXTERNAL = "MISSING_EXTERNAL"
    DUPLICATE = "DUPLICATE"
    UNDER_REVIEW = "UNDER_REVIEW"
    RESOLVED = "RESOLVED"
    IGNORED = "IGNORED"


class ReconciliationRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "reconciliation_runs"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    reference: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    source_type: Mapped[str] = mapped_column(String(30), nullable=False)
    source_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    provider_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    strategy: Mapped[str] = mapped_column(
        String(30), nullable=False, default=ReconciliationStrategy.EXTERNAL_ID_THEN_AMOUNT.value
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ReconciliationRunStatus.PENDING.value, index=True
    )
    period_start: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    period_end: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    time_tolerance_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=300)
    amount_tolerance: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))

    total_external: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_internal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    matched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mismatched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_internal_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_external_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duplicate_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    external_total: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    internal_total: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    input_metadata: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    summary: Mapped[dict | None] = mapped_column(JSONType, nullable=True)

    items: Mapped[list[ReconciliationItem]] = relationship(
        back_populates="run", cascade="all, delete-orphan", passive_deletes=True
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','RUNNING','COMPLETED','FAILED')", name="reconciliation_run_status_valid"
        ),
        CheckConstraint(
            "strategy IN ('EXTERNAL_ID','EXTERNAL_ID_THEN_AMOUNT','FUZZY')",
            name="reconciliation_strategy_valid",
        ),
        CheckConstraint("period_end >= period_start", name="reconciliation_period_valid"),
        CheckConstraint("time_tolerance_seconds >= 0", name="reconciliation_tolerance_non_negative"),
        Index("ix_reconciliation_runs_org_period", "organization_id", "period_start", "period_end"),
    )


class ReconciliationItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "reconciliation_items"

    run_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("reconciliation_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    external_reference: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    internal_reference: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    external_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    internal_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    difference: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    external_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    internal_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    external_occurred_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    internal_occurred_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    time_difference_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    match_strategy: Mapped[str | None] = mapped_column(String(40), nullable=True)
    match_confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3, asdecimal=True), nullable=True)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    exception_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    raw_external: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    raw_internal: Mapped[dict | None] = mapped_column(JSONType, nullable=True)

    run: Mapped[ReconciliationRun] = relationship(back_populates="items")

    __table_args__ = (
        CheckConstraint(
            "status IN ('MATCHED','MISMATCHED','MISSING_INTERNAL','MISSING_EXTERNAL','DUPLICATE',"
            "'UNDER_REVIEW','RESOLVED','IGNORED')",
            name="reconciliation_item_status_valid",
        ),
        CheckConstraint(
            "match_confidence IS NULL OR (match_confidence >= 0 AND match_confidence <= 1)",
            name="reconciliation_confidence_range",
        ),
        Index("ix_reconciliation_items_run_status", "run_id", "status"),
    )


class ReconciliationExceptionLog(UUIDPrimaryKeyMixin, Base):
    """Manual exception handling trail."""

    __tablename__ = "reconciliation_exception_logs"

    item_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("reconciliation_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    new_status: Mapped[str] = mapped_column(String(24), nullable=False)
    note: Mapped[str] = mapped_column(String(1000), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)

    __table_args__ = (UniqueConstraint("item_id", "occurred_at", name="uq_exception_log_time"),)
