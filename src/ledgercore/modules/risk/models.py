"""Risk rule, assessment and event models."""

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
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from ledgercore.shared.database.base import JSONType, TimestampMixin, TZDateTime, UUIDPrimaryKeyMixin
from ledgercore.shared.database.orm import Base
from ledgercore.shared.domain import StrEnum


class RiskLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @classmethod
    def ordered(cls) -> list[str]:
        return [cls.LOW.value, cls.MEDIUM.value, cls.HIGH.value, cls.CRITICAL.value]


class RiskDecision(StrEnum):
    ALLOW = "ALLOW"
    REVIEW = "REVIEW"
    BLOCK = "BLOCK"


class ReviewStatus(StrEnum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class RiskRule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A configurable, deterministic detection rule."""

    __tablename__ = "risk_rules"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    code: Mapped[str] = mapped_column(String(60), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    rule_type: Mapped[str] = mapped_column(String(40), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default=RiskLevel.MEDIUM.value)
    weight: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    config: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)

    __table_args__ = (
        CheckConstraint("severity IN ('LOW','MEDIUM','HIGH','CRITICAL')", name="risk_rule_severity_valid"),
        CheckConstraint("weight >= 0 AND weight <= 100", name="risk_rule_weight_range"),
        CheckConstraint("version >= 1", name="risk_rule_version_positive"),
        Index("ix_risk_rules_active", "organization_id", "is_active"),
    )


class RiskAssessment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The evaluation of one transaction against all active rules."""

    __tablename__ = "risk_assessments"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    payment_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default=RiskLevel.LOW.value, index=True)
    decision: Mapped[str] = mapped_column(String(12), nullable=False, default=RiskDecision.ALLOW.value)
    triggered_rules: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    evidence: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    model_version: Mapped[str | None] = mapped_column(String(60), nullable=True)
    model_score: Mapped[Decimal | None] = mapped_column(Numeric(8, 6, asdecimal=True), nullable=True)
    explainability: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    review_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ReviewStatus.NOT_REQUIRED.value
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    review_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    evaluated_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    evaluation_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        CheckConstraint("score >= 0 AND score <= 100", name="risk_score_range"),
        CheckConstraint("level IN ('LOW','MEDIUM','HIGH','CRITICAL')", name="risk_level_valid"),
        CheckConstraint("decision IN ('ALLOW','REVIEW','BLOCK')", name="risk_decision_valid"),
        CheckConstraint(
            "review_status IN ('NOT_REQUIRED','PENDING','APPROVED','REJECTED')",
            name="risk_review_status_valid",
        ),
        Index("ix_risk_assessments_org_time", "organization_id", "evaluated_at"),
    )


class RiskEvent(UUIDPrimaryKeyMixin, Base):
    """A single rule firing, with its evidence."""

    __tablename__ = "risk_events"

    assessment_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("risk_assessments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("risk_rules.id", ondelete="SET NULL"), nullable=True
    )
    rule_code: Mapped[str] = mapped_column(String(60), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    weight: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    evidence: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)

    __table_args__ = (
        CheckConstraint("severity IN ('LOW','MEDIUM','HIGH','CRITICAL')", name="risk_event_severity_valid"),
    )
