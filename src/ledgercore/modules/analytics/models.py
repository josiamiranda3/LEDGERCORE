"""Analytics persistence: materialized snapshots and reporting jobs."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Numeric, String
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from ledgercore.shared.database.base import JSONType, TimestampMixin, TZDateTime, UUIDPrimaryKeyMixin
from ledgercore.shared.database.orm import Base


class AnalyticsSnapshot(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A cached aggregation. Always reproducible from source tables."""

    __tablename__ = "analytics_snapshots"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    metric: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    dimensions: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    period_start: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    period_end: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    value_numeric: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    value_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    value_json: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    generated_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)

    __table_args__ = (
        CheckConstraint("period_end >= period_start", name="snapshot_period_valid"),
        Index("ix_analytics_snapshot_lookup", "organization_id", "metric", "period_start"),
    )


class ReportingJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Async report generation tracking."""

    __tablename__ = "reporting_jobs"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    report_type: Mapped[str] = mapped_column(String(60), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING")
    parameters: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','RUNNING','COMPLETED','FAILED')", name="reporting_job_status_valid"
        ),
    )
