"""Fee rule and assessment persistence.

Versioning model: ``FeeRule`` is the stable identity; ``FeeRuleVersion`` is an
immutable snapshot of the pricing parameters. Every assessment stores the
``rule_version_id`` it used, so changing a rule tomorrow never rewrites the
economics of a transaction processed today.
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


class FeeCalculationType(StrEnum):
    FIXED = "FIXED"
    PERCENTAGE = "PERCENTAGE"
    TIERED = "TIERED"
    MIXED = "MIXED"


class FeeRule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Stable identity of a pricing rule."""

    __tablename__ = "fee_rules"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    code: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    transaction_type: Mapped[str | None] = mapped_column(String(30), nullable=True, index=True)
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("account_products.id", ondelete="SET NULL"), nullable=True
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    effective_from: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    effective_until: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    versions: Mapped[list[FeeRuleVersion]] = relationship(
        back_populates="rule", cascade="all, delete-orphan", passive_deletes=True,
        order_by="FeeRuleVersion.version",
    )

    __table_args__ = (
        UniqueConstraint("organization_id", "code", name="uq_fee_rule_org_code"),
        CheckConstraint("current_version >= 1", name="fee_rule_version_positive"),
        Index("ix_fee_rules_lookup", "organization_id", "transaction_type", "is_active"),
    )


class FeeRuleVersion(UUIDPrimaryKeyMixin, Base):
    """Immutable pricing parameters. Never updated after creation."""

    __tablename__ = "fee_rule_versions"

    fee_rule_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("fee_rules.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    calculation_type: Mapped[str] = mapped_column(String(20), nullable=False)
    fixed_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    percentage_rate: Mapped[Decimal | None] = mapped_column(Numeric(12, 8, asdecimal=True), nullable=True)
    minimum_fee: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    maximum_fee: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    tiers: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    apply_to_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    rounding_policy: Mapped[str] = mapped_column(String(20), nullable=False, default="HALF_UP")
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)

    rule: Mapped[FeeRule] = relationship(back_populates="versions")

    __table_args__ = (
        UniqueConstraint("fee_rule_id", "version", name="uq_fee_rule_version"),
        CheckConstraint(
            "calculation_type IN ('FIXED','PERCENTAGE','TIERED','MIXED')",
            name="fee_calculation_type_valid",
        ),
        CheckConstraint("version >= 1", name="fee_version_positive"),
        CheckConstraint(
            "fixed_amount IS NULL OR fixed_amount >= 0", name="fee_fixed_non_negative"
        ),
        CheckConstraint(
            "percentage_rate IS NULL OR (percentage_rate >= 0 AND percentage_rate <= 1)",
            name="fee_percentage_range",
        ),
    )


class FeeExemption(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Waiver of a rule for an account/org, optionally time-boxed."""

    __tablename__ = "fee_exemptions"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    fee_rule_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("fee_rules.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=True
    )
    reason: Mapped[str] = mapped_column(String(300), nullable=False)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    effective_from: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    effective_until: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)

    __table_args__ = (Index("ix_fee_exemptions_lookup", "organization_id", "fee_rule_id", "account_id"),)


class FeeAssessment(UUIDPrimaryKeyMixin, Base):
    """An applied fee, frozen with the rule version that produced it."""

    __tablename__ = "fee_assessments"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    fee_rule_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("fee_rules.id", ondelete="RESTRICT"), nullable=False
    )
    fee_rule_version_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("fee_rule_versions.id", ondelete="RESTRICT"), nullable=False
    )
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    account_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    journal_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    base_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    waived: Mapped[bool] = mapped_column(nullable=False, default=False)
    waiver_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    calculation_inputs: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    assessed_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    reversed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    __table_args__ = (
        CheckConstraint("fee_amount >= 0", name="fee_assessment_non_negative"),
        CheckConstraint("base_amount >= 0", name="fee_assessment_base_non_negative"),
        CheckConstraint("rule_version >= 1", name="fee_assessment_version_positive"),
        Index("ix_fee_assessments_org_time", "organization_id", "assessed_at"),
    )
