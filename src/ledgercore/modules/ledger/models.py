"""Ledger persistence: chart of accounts, journals and entries.

Design invariants (see ADR-002, ADR-009):

* ``SUM(debits) == SUM(credits)`` for every posted journal, enforced in the
  service *and* re-verified before commit.
* Posted journals and their entries are immutable. The database rejects
  UPDATE/DELETE through triggers (migration ``0002_ledger_guards``).
* Corrections happen only through compensating (reversal) journals.
* Sign convention: every balance row stores raw ``debit_total`` and
  ``credit_total``. ``balance_debit_minus_credit`` is always
  ``debit_total - credit_total``; ``natural_balance`` presents the value in
  the account's normal side.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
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


class AccountClass(StrEnum):
    """The five fundamental accounting classes."""

    ASSET = "ASSET"
    LIABILITY = "LIABILITY"
    EQUITY = "EQUITY"
    REVENUE = "REVENUE"
    EXPENSE = "EXPENSE"


class AccountNature(StrEnum):
    """Normal balance side of an account."""

    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


#: Which side increases which class. This mapping, not intuition about
#: "money leaving", is what gives a debit its meaning (ADR-002).
NATURAL_SIDE_BY_CLASS: dict[str, str] = {
    AccountClass.ASSET.value: AccountNature.DEBIT.value,
    AccountClass.EXPENSE.value: AccountNature.DEBIT.value,
    AccountClass.LIABILITY.value: AccountNature.CREDIT.value,
    AccountClass.EQUITY.value: AccountNature.CREDIT.value,
    AccountClass.REVENUE.value: AccountNature.CREDIT.value,
}


class LedgerAccountStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    CLOSED = "CLOSED"


class EntryDirection(StrEnum):
    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


class JournalStatus(StrEnum):
    DRAFT = "DRAFT"
    POSTED = "POSTED"
    REVERSED = "REVERSED"


class JournalType(StrEnum):
    TRANSFER = "TRANSFER"
    DEPOSIT = "DEPOSIT"
    WITHDRAWAL = "WITHDRAWAL"
    PAYMENT = "PAYMENT"
    REFUND = "REFUND"
    FEE = "FEE"
    FX_CONVERSION = "FX_CONVERSION"
    RESERVATION = "RESERVATION"
    REVERSAL = "REVERSAL"
    ADJUSTMENT = "ADJUSTMENT"
    OPENING = "OPENING"
    CLOSING = "CLOSING"
    SETTLEMENT = "SETTLEMENT"


class LedgerAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A node in the chart of accounts.

    Only ``is_postable`` (leaf) accounts may receive journal entries; parents
    are reporting roll-ups.
    """

    __tablename__ = "ledger_accounts"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ledger_accounts.id", ondelete="RESTRICT"), nullable=True
    )
    code: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(String(400), nullable=True)
    account_class: Mapped[str] = mapped_column(String(20), nullable=False)
    nature: Mapped[str] = mapped_column(String(10), nullable=False)
    currency: Mapped[str] = mapped_column(
        String(3), ForeignKey("currencies.code", ondelete="RESTRICT"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=LedgerAccountStatus.ACTIVE.value
    )
    is_postable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: When False, a posting that would drive the natural balance negative is
    #: rejected. Customer accounts set this to False; contra/internal accounts
    #: (e.g. FX position, fee revenue) may allow it.
    allows_negative: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    allows_overdraft: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    overdraft_limit: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    purpose: Mapped[str | None] = mapped_column(String(40), nullable=True)
    attributes: Mapped[dict | None] = mapped_column(JSONType, nullable=True)

    __table_args__ = (
        UniqueConstraint("organization_id", "code", "currency", name="uq_ledger_account_code_currency"),
        CheckConstraint(
            "account_class IN ('ASSET','LIABILITY','EQUITY','REVENUE','EXPENSE')",
            name="ledger_account_class_valid",
        ),
        CheckConstraint("nature IN ('DEBIT','CREDIT')", name="ledger_account_nature_valid"),
        CheckConstraint("status IN ('ACTIVE','SUSPENDED','CLOSED')", name="ledger_account_status_valid"),
        CheckConstraint("char_length(currency) = 3", name="ledger_account_currency_len"),
        CheckConstraint(
            "overdraft_limit IS NULL OR overdraft_limit >= 0", name="ledger_overdraft_non_negative"
        ),
        Index("ix_ledger_accounts_org_class", "organization_id", "account_class"),
    )

    @property
    def natural_side(self) -> str:
        return NATURAL_SIDE_BY_CLASS[self.account_class]


class Journal(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One accounting operation. Immutable once ``status == POSTED``."""

    __tablename__ = "journals"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    journal_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    journal_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=JournalStatus.DRAFT.value)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    functional_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BRL")
    description: Mapped[str] = mapped_column(String(400), nullable=False)
    reference_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    reference_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    total_debit: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    total_credit: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    functional_total_debit: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    functional_total_credit: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    entry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    posted_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True, index=True)
    posted_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    reverses_journal_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("journals.id", ondelete="RESTRICT"), nullable=True
    )
    reversed_by_journal_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("journals.id", ondelete="RESTRICT"), nullable=True
    )
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)

    entries: Mapped[list[JournalEntry]] = relationship(
        back_populates="journal",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="JournalEntry.line_number",
    )

    __table_args__ = (
        UniqueConstraint("organization_id", "journal_number", name="uq_journal_number_per_org"),
        CheckConstraint("status IN ('DRAFT','POSTED','REVERSED')", name="journal_status_valid"),
        CheckConstraint(
            "journal_type IN ('TRANSFER','DEPOSIT','WITHDRAWAL','PAYMENT','REFUND','FEE',"
            "'FX_CONVERSION','RESERVATION','REVERSAL','ADJUSTMENT','OPENING','CLOSING','SETTLEMENT')",
            name="journal_type_valid",
        ),
        CheckConstraint("total_debit >= 0 AND total_credit >= 0", name="journal_totals_non_negative"),
        CheckConstraint("entry_count >= 0", name="journal_entry_count_non_negative"),
        # The accounting equation, enforced by the database itself.
        CheckConstraint(
            "status <> 'POSTED' OR total_debit = total_credit",
            name="journal_balanced_debits_eq_credits",
        ),
        CheckConstraint(
            "status <> 'POSTED' OR functional_total_debit = functional_total_credit",
            name="journal_balanced_functional",
        ),
        Index("ix_journals_org_posted", "organization_id", "posted_at"),
        Index("ix_journals_reference", "reference_type", "reference_id"),
    )

    @property
    def is_posted(self) -> bool:
        return self.status == JournalStatus.POSTED.value

    @property
    def is_balanced(self) -> bool:
        return self.total_debit == self.total_credit


class JournalEntry(UUIDPrimaryKeyMixin, Base):
    """A single debit or credit line. Append-only."""

    __tablename__ = "journal_entries"

    journal_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("journals.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    ledger_account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ledger_accounts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(6), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    functional_amount: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    functional_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BRL")
    exchange_rate: Mapped[Decimal] = mapped_column(Numeric(38, 18, asdecimal=True), nullable=False, default=Decimal(1))
    description: Mapped[str | None] = mapped_column(String(400), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)

    journal: Mapped[Journal] = relationship(back_populates="entries")

    __table_args__ = (
        UniqueConstraint("journal_id", "line_number", name="uq_journal_entry_line"),
        CheckConstraint("direction IN ('DEBIT','CREDIT')", name="journal_entry_direction_valid"),
        CheckConstraint("amount > 0", name="journal_entry_amount_positive"),
        CheckConstraint("line_number > 0", name="journal_entry_line_positive"),
        Index("ix_journal_entries_account_created", "ledger_account_id", "created_at"),
        # Declared here so the model and the migration-created schema agree
        # (see migration 0002_ledger_guards); `alembic check` must stay clean.
        Index(
            "ix_journal_entries_org_created",
            "organization_id",
            text("created_at DESC"),
        ),
    )


class AccountBalance(Base):
    """Projection of a ledger account's totals (ADR-010).

    This is a cache/reporting projection: the journal entries remain the
    source of truth and the row can always be rebuilt from them.
    """

    __tablename__ = "account_balances"

    ledger_account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ledger_accounts.id", ondelete="RESTRICT"), primary_key=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    debit_total: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    credit_total: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    entry_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_entry_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)

    __table_args__ = (
        CheckConstraint("debit_total >= 0 AND credit_total >= 0", name="balance_totals_non_negative"),
        CheckConstraint("entry_count >= 0", name="balance_entry_count_non_negative"),
    )

    @property
    def balance_debit_minus_credit(self) -> Decimal:
        return self.debit_total - self.credit_total

    def natural_balance(self, nature: str) -> Decimal:
        if nature == AccountNature.DEBIT.value:
            return self.debit_total - self.credit_total
        return self.credit_total - self.debit_total


class BalanceSnapshot(UUIDPrimaryKeyMixin, Base):
    """Periodic point-in-time capture used for reconstruction verification."""

    __tablename__ = "balance_snapshots"

    ledger_account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ledger_accounts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    debit_total: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    credit_total: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False)
    entry_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    snapshot_type: Mapped[str] = mapped_column(String(20), nullable=False, default="PERIODIC")
    is_consistent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notes: Mapped[str | None] = mapped_column(String(400), nullable=True)

    __table_args__ = (Index("ix_balance_snapshots_account_time", "ledger_account_id", "captured_at"),)


class JournalSequence(Base):
    """Per-organization monotonic journal counter (gapless by row lock)."""

    __tablename__ = "journal_sequences"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    last_number: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
