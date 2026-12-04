"""Organizations and membership models â€” the tenancy boundary of LEDGERCORE."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ledgercore.shared.database.base import JSONType, TimestampMixin, TZDateTime, UUIDPrimaryKeyMixin
from ledgercore.shared.database.orm import Base
from ledgercore.shared.domain import StrEnum


class OrganizationType(StrEnum):
    FINTECH = "FINTECH"
    MERCHANT = "MERCHANT"
    MARKETPLACE = "MARKETPLACE"
    BANK = "BANK"
    INTERNAL = "INTERNAL"


class OrganizationStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    CLOSED = "CLOSED"


class MemberRole(StrEnum):
    OWNER = "OWNER"
    ADMIN = "ADMIN"
    OPERATOR = "OPERATOR"
    ANALYST = "ANALYST"
    AUDITOR = "AUDITOR"
    VIEWER = "VIEWER"


class Organization(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A tenant. Every financial row in the system is scoped to one of these."""

    __tablename__ = "organizations"

    slug: Mapped[str] = mapped_column(String(80), nullable=False, unique=True, index=True)
    legal_name: Mapped[str] = mapped_column(String(200), nullable=False)
    trade_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    organization_type: Mapped[str] = mapped_column(
        String(30), nullable=False, default=OrganizationType.FINTECH.value
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=OrganizationStatus.ACTIVE.value
    )
    country_code: Mapped[str] = mapped_column(String(2), nullable=False, default="BR")
    functional_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BRL")
    default_timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    settings: Mapped[dict | None] = mapped_column(JSONType, nullable=True, default=dict)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    memberships: Mapped[list[Membership]] = relationship(
        back_populates="organization", cascade="all, delete-orphan", passive_deletes=True
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('ACTIVE','SUSPENDED','CLOSED')", name="organization_status_valid"
        ),
        CheckConstraint(
            "organization_type IN ('FINTECH','MERCHANT','MARKETPLACE','BANK','INTERNAL')",
            name="organization_type_valid",
        ),
        CheckConstraint("char_length(country_code) = 2", name="country_code_len"),
        CheckConstraint("char_length(functional_currency) = 3", name="functional_currency_len"),
    )


class Membership(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """User â†” organization link carrying the member's base role."""

    __tablename__ = "memberships"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False, default=MemberRole.VIEWER.value)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True, server_default="true")
    invited_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    joined_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    limits_overrides: Mapped[dict | None] = mapped_column(JSONType, nullable=True)

    organization: Mapped[Organization] = relationship(back_populates="memberships")

    __table_args__ = (
        UniqueConstraint("organization_id", "user_id", name="uq_membership_org_user"),
        CheckConstraint(
            "role IN ('OWNER','ADMIN','OPERATOR','ANALYST','AUDITOR','VIEWER')",
            name="membership_role_valid",
        ),
        Index("ix_memberships_user_active", "user_id", "is_active"),
    )


class OrganizationLimit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Organization-level limits (amount caps and throughput caps)."""

    __tablename__ = "organization_limits"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    limit_type: Mapped[str] = mapped_column(String(40), nullable=False)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    max_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    limit_window: Mapped[str] = mapped_column("limit_window", String(20), nullable=False, default="DAILY")
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)

    __table_args__ = (
        UniqueConstraint(
            "organization_id", "limit_type", "currency", "limit_window", name="uq_org_limit_scope"
        ),
        CheckConstraint("limit_window IN ('DAILY','MONTHLY','PER_TRANSACTION','TOTAL')", name="org_limit_window"),
    )

