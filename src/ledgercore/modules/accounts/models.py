"""Account models: products, holders and the accounts themselves."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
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


class AccountType(StrEnum):
    CHECKING = "CHECKING"
    SAVINGS = "SAVINGS"
    WALLET = "WALLET"
    MERCHANT = "MERCHANT"
    INTERNAL = "INTERNAL"
    CLEARING = "CLEARING"


class AccountStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    BLOCKED = "BLOCKED"
    CLOSED = "CLOSED"

    @classmethod
    def operable(cls) -> tuple[str, ...]:
        """Statuses that allow new postings."""
        return (cls.ACTIVE.value,)

    @classmethod
    def fundable(cls) -> tuple[str, ...]:
        """Statuses that can receive value (credits) even if not spendable."""
        return (cls.ACTIVE.value, cls.SUSPENDED.value)


class HolderType(StrEnum):
    INDIVIDUAL = "INDIVIDUAL"
    BUSINESS = "BUSINESS"
    ORGANIZATION = "ORGANIZATION"


class AccountProduct(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A product template: defaults and constraints applied to new accounts."""

    __tablename__ = "account_products"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True
    )
    code: Mapped[str] = mapped_column(String(40), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    account_type: Mapped[str] = mapped_column(String(20), nullable=False)
    currency: Mapped[str] = mapped_column(
        String(3), ForeignKey("currencies.code", ondelete="RESTRICT"), nullable=False
    )
    allows_overdraft: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    overdraft_limit: Mapped[Any] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    per_transaction_limit: Mapped[Any] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    daily_limit: Mapped[Any] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    monthly_limit: Mapped[Any] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    min_balance: Mapped[Any] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    fee_rule_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    attributes: Mapped[dict | None] = mapped_column(JSONType, nullable=True)

    __table_args__ = (
        UniqueConstraint("organization_id", "code", name="uq_account_product_org_code"),
        CheckConstraint(
            "account_type IN ('CHECKING','SAVINGS','WALLET','MERCHANT','INTERNAL','CLEARING')",
            name="account_product_type_valid",
        ),
        CheckConstraint("overdraft_limit IS NULL OR overdraft_limit >= 0", name="overdraft_non_negative"),
    )


class Account(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A customer-facing account denominated in exactly one currency."""

    __tablename__ = "accounts"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("account_products.id", ondelete="SET NULL"), nullable=True
    )
    account_number: Mapped[str] = mapped_column(String(32), nullable=False, unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(160), nullable=False)
    account_type: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=AccountStatus.ACTIVE.value)
    currency: Mapped[str] = mapped_column(
        String(3), ForeignKey("currencies.code", ondelete="RESTRICT"), nullable=False, index=True
    )
    functional_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BRL")

    #: The double-entry account backing this customer account.
    ledger_account_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ledger_accounts.id", ondelete="RESTRICT"), nullable=True
    )

    allows_overdraft: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    overdraft_limit: Mapped[Any] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    min_balance: Mapped[Any] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    per_transaction_limit: Mapped[Any] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    daily_limit: Mapped[Any] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    monthly_limit: Mapped[Any] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)

    opened_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    status_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    attributes: Mapped[dict | None] = mapped_column(JSONType, nullable=True)

    holders: Mapped[list[AccountHolder]] = relationship(
        back_populates="account", cascade="all, delete-orphan", passive_deletes=True
    )
    product: Mapped[AccountProduct | None] = relationship()

    __table_args__ = (
        CheckConstraint(
            "account_type IN ('CHECKING','SAVINGS','WALLET','MERCHANT','INTERNAL','CLEARING')",
            name="account_type_valid",
        ),
        CheckConstraint(
            "status IN ('ACTIVE','SUSPENDED','BLOCKED','CLOSED')", name="account_status_valid"
        ),
        CheckConstraint("char_length(currency) = 3", name="account_currency_len"),
        CheckConstraint("version >= 1", name="account_version_positive"),
        Index("ix_accounts_org_status", "organization_id", "status"),
        Index("ix_accounts_org_currency", "organization_id", "currency"),
    )

    @property
    def is_operable(self) -> bool:
        return self.status == AccountStatus.ACTIVE.value


class AccountHolder(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A natural or legal person (or org) linked to an account."""

    __tablename__ = "account_holders"

    account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    holder_type: Mapped[str] = mapped_column(String(20), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    document_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    document_number: Mapped[str | None] = mapped_column(String(40), nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ownership_percentage: Mapped[Any] = mapped_column(Numeric(5, 2, asdecimal=True), nullable=True)

    account: Mapped[Account] = relationship(back_populates="holders")

    __table_args__ = (
        CheckConstraint("holder_type IN ('INDIVIDUAL','BUSINESS','ORGANIZATION')", name="holder_type_valid"),
        CheckConstraint(
            "ownership_percentage IS NULL OR (ownership_percentage >= 0 AND ownership_percentage <= 100)",
            name="ownership_range",
        ),
        Index("ix_account_holders_account_primary", "account_id", "is_primary"),
    )


class AccountStatusHistory(UUIDPrimaryKeyMixin, Base):
    """Append-only record of account status changes."""

    __tablename__ = "account_status_history"

    account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    previous_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    new_status: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    changed_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    changed_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
