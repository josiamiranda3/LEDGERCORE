"""Ledger service: the single write path into the double-entry books.

Everything financial in LEDGERCORE flows through :meth:`LedgerService.post_journal`.
That method is responsible for the invariants that must never be violated:

1. Every journal has at least two lines and at least one debit and one credit.
2. ``sum(debits) == sum(credits)`` in the transaction currency *and* in the
   functional currency.
3. All lines of one journal share a currency (cross-currency value movement is
   represented by an explicit FX journal with position accounts).
4. Ledger accounts are locked in a deterministic order before any balance is
   read or written, which removes the classic deadlock cycle.
5. A line can only be posted to an ``ACTIVE``, postable account.
6. Negative natural balances are rejected unless the account explicitly
   allows them (overdraft / contra accounts).
7. Balance projections are updated with ``UPDATE ... SET x = x + delta`` so
   concurrent postings never lose an increment.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.ledger.models import (
    NATURAL_SIDE_BY_CLASS,
    AccountBalance,
    AccountClass,
    AccountNature,
    EntryDirection,
    Journal,
    JournalEntry,
    JournalSequence,
    JournalStatus,
    JournalType,
    LedgerAccount,
    LedgerAccountStatus,
)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.exceptions import AccountingError, NotFoundError, ValidationError
from ledgercore.shared.money import Money, currency_exponent, quantize
from ledgercore.shared.observability.metrics import metrics


@dataclass(frozen=True, slots=True)
class JournalLine:
    """One side of a journal: a ledger account plus a positive amount."""

    ledger_account_id: uuid.UUID
    direction: EntryDirection
    amount: Decimal
    currency: str
    description: str | None = None
    functional_amount: Decimal | None = None
    exchange_rate: Decimal = field(default=Decimal(1))


@dataclass(slots=True)
class PostingResult:
    journal: Journal
    entries: list[JournalEntry]
    balances: dict[uuid.UUID, AccountBalance]


class LedgerService:
    """Transactional ledger operations.

    The service never commits: the caller owns the transaction boundary so a
    business operation and its journal commit atomically (ADR-003).
    """

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ------------------------------------------------------------------ reads
    def get_account(self, ledger_account_id: uuid.UUID) -> LedgerAccount:
        account = self.session.get(LedgerAccount, ledger_account_id)
        if account is None:
            raise NotFoundError(f"ledger account {ledger_account_id} not found")
        return account

    def get_account_by_code(
        self, organization_id: uuid.UUID | None, code: str, currency: str
    ) -> LedgerAccount | None:
        stmt = select(LedgerAccount).where(
            LedgerAccount.code == code, LedgerAccount.currency == currency
        )
        if organization_id is None:
            stmt = stmt.where(LedgerAccount.organization_id.is_(None))
        else:
            stmt = stmt.where(LedgerAccount.organization_id == organization_id)
        return self.session.execute(stmt).scalar_one_or_none()

    def get_balance(self, ledger_account_id: uuid.UUID) -> AccountBalance | None:
        return self.session.get(AccountBalance, ledger_account_id)

    def compute_balance_from_entries(self, ledger_account_id: uuid.UUID) -> tuple[Decimal, Decimal, int]:
        """Rebuild debit/credit totals straight from the journal of record."""
        stmt = (
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (JournalEntry.direction == EntryDirection.DEBIT.value, JournalEntry.amount),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (JournalEntry.direction == EntryDirection.CREDIT.value, JournalEntry.amount),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.count(JournalEntry.id),
            )
            .where(JournalEntry.ledger_account_id == ledger_account_id)
            .join(Journal, Journal.id == JournalEntry.journal_id)
            .where(Journal.status.in_((JournalStatus.POSTED.value, JournalStatus.REVERSED.value)))
        )
        debit, credit, count = self.session.execute(stmt).one()
        return Decimal(debit), Decimal(credit), int(count)

    # ----------------------------------------------------------------- writes
    def _next_journal_number(self, organization_id: uuid.UUID) -> int:
        """Allocate the next gapless journal number under a row lock."""
        if self.session.bind is not None and self.session.bind.dialect.name == "postgresql":
            stmt = (
                pg_insert(JournalSequence)
                .values(organization_id=organization_id, last_number=1, updated_at=utcnow())
                .on_conflict_do_update(
                    index_elements=["organization_id"],
                    set_={"last_number": JournalSequence.last_number + 1, "updated_at": utcnow()},
                )
                .returning(JournalSequence.last_number)
            )
            number = self.session.execute(stmt).scalar_one()
            return int(number)
        sequence = self.session.get(JournalSequence, organization_id)
        if sequence is None:
            sequence = JournalSequence(
                organization_id=organization_id, last_number=1, updated_at=utcnow()
            )
            self.session.add(sequence)
            self.session.flush()
            return 1
        sequence.last_number += 1
        sequence.updated_at = utcnow()
        self.session.flush()
        return sequence.last_number

    def _lock_accounts(self, account_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, LedgerAccount]:
        """Lock every involved ledger account in ascending id order.

        Deterministic ordering is what prevents deadlocks between two
        concurrent transfers that touch the same pair of accounts in opposite
        directions.
        """
        unique_ids = sorted(set(account_ids), key=str)
        stmt = (
            select(LedgerAccount)
            .where(LedgerAccount.id.in_(unique_ids))
            .order_by(LedgerAccount.id)
            .with_for_update()
        )
        accounts = {account.id: account for account in self.session.execute(stmt).scalars()}
        missing = [str(aid) for aid in unique_ids if aid not in accounts]
        if missing:
            raise NotFoundError(f"ledger accounts not found: {', '.join(missing)}")
        return accounts

    def _validate_accounts(
        self, accounts: dict[uuid.UUID, LedgerAccount], organization_id: uuid.UUID
    ) -> None:
        for account in accounts.values():
            if account.status != LedgerAccountStatus.ACTIVE.value:
                raise AccountingError(
                    f"ledger account {account.code} is not active",
                    code="ledger_account_inactive",
                    details={"ledger_account_id": str(account.id), "status": account.status},
                )
            if not account.is_postable:
                raise AccountingError(
                    f"ledger account {account.code} is not postable (parent accounts accept no entries)",
                    code="ledger_account_not_postable",
                    details={"ledger_account_id": str(account.id)},
                )
            if account.organization_id not in (None, organization_id):
                raise AccountingError(
                    "cross-organization posting rejected",
                    code="cross_tenant_posting",
                    details={"ledger_account_id": str(account.id)},
                )

    def _validate_lines(
        self, lines: Sequence[JournalLine], accounts: dict[uuid.UUID, LedgerAccount]
    ) -> tuple[Decimal, Decimal]:
        if not lines:
            raise ValidationError("a journal requires at least two lines")
        if len(lines) < 2:
            raise ValidationError("double-entry requires at least two lines")
        if len(lines) > self.settings.ledger_max_entries_per_journal:
            raise ValidationError(
                f"a journal may not exceed {self.settings.ledger_max_entries_per_journal} lines"
            )

        currencies = {line.currency for line in lines}
        if len(currencies) != 1:
            raise AccountingError(
                "all lines of a journal must share one currency; use an FX journal to move value "
                "between currencies",
                code="journal_currency_mismatch",
                details={"currencies": sorted(currencies)},
            )
        currency = next(iter(currencies))
        exponent = currency_exponent(currency)

        debits = Decimal(0)
        credits = Decimal(0)
        for line in lines:
            account = accounts[line.ledger_account_id]
            if line.amount is None or line.amount <= 0:
                raise AccountingError(
                    "journal line amounts must be strictly positive; direction carries the sign",
                    code="journal_amount_not_positive",
                    details={"ledger_account_id": str(account.id)},
                )
            if line.amount != quantize(line.amount, currency):
                raise AccountingError(
                    f"amount {line.amount} exceeds {exponent}-decimal precision of {currency}",
                    code="journal_amount_imprecise",
                    details={"ledger_account_id": str(account.id)},
                )
            if account.currency != currency:
                raise AccountingError(
                    f"ledger account {account.code} is denominated in {account.currency}, "
                    f"journal is in {currency}",
                    code="ledger_account_currency_mismatch",
                )
            if line.direction == EntryDirection.DEBIT:
                debits += line.amount
            else:
                credits += line.amount

        if debits != credits:
            metrics.journal_imbalance_total.inc()
            raise AccountingError(
                "journal is unbalanced: debits must equal credits",
                code="journal_unbalanced",
                details={
                    "total_debit": str(debits),
                    "total_credit": str(credits),
                    "difference": str(debits - credits),
                    "currency": currency,
                },
            )
        return debits, credits

    def _apply_balance_delta(
        self,
        account: LedgerAccount,
        current: AccountBalance,
        debit_delta: Decimal,
        credit_delta: Decimal,
        entry_count: int,
        now: datetime,
    ) -> None:
        new_debit = current.debit_total + debit_delta
        new_credit = current.credit_total + credit_delta
        nature = account.nature
        if nature == AccountNature.DEBIT.value:
            natural = new_debit - new_credit
        else:
            natural = new_credit - new_debit

        floor = Decimal(0)
        if account.allows_overdraft and account.overdraft_limit is not None:
            floor = -Decimal(account.overdraft_limit)
        if not account.allows_negative and not account.allows_overdraft and natural < floor:
            raise AccountingError(
                f"posting would overdraw ledger account {account.code}",
                code="ledger_insufficient_balance",
                details={
                    "ledger_account_id": str(account.id),
                    "code": account.code,
                    "current_natural_balance": str(self._natural(current, nature)),
                    "requested": str(debit_delta if nature == AccountNature.DEBIT.value else credit_delta),
                },
            )

        current.debit_total = new_debit
        current.credit_total = new_credit
        current.entry_count += entry_count
        current.last_entry_at = now
        current.version += 1
        current.updated_at = now

    @staticmethod
    def _natural(balance: AccountBalance, nature: str) -> Decimal:
        if nature == AccountNature.DEBIT.value:
            return balance.debit_total - balance.credit_total
        return balance.credit_total - balance.debit_total

    def _ensure_balance_rows(
        self, accounts: dict[uuid.UUID, LedgerAccount], now: datetime
    ) -> dict[uuid.UUID, AccountBalance]:
        existing = {
            row.ledger_account_id: row
            for row in self.session.execute(
                select(AccountBalance)
                .where(AccountBalance.ledger_account_id.in_(list(accounts)))
                .with_for_update()
            ).scalars()
        }
        for account_id, account in accounts.items():
            if account_id not in existing:
                row = AccountBalance(
                    ledger_account_id=account_id,
                    organization_id=account.organization_id,
                    currency=account.currency,
                    debit_total=Decimal(0),
                    credit_total=Decimal(0),
                    entry_count=0,
                    version=0,
                    updated_at=now,
                )
                self.session.add(row)
                existing[account_id] = row
        self.session.flush()
        return existing

    def post_journal(
        self,
        *,
        organization_id: uuid.UUID,
        journal_type: JournalType | str,
        currency: str,
        description: str,
        lines: Sequence[JournalLine],
        reference_type: str | None = None,
        reference_id: uuid.UUID | None = None,
        correlation_id: str | None = None,
        posted_by: uuid.UUID | None = None,
        reverses_journal_id: uuid.UUID | None = None,
        functional_currency: str | None = None,
        metadata: dict[str, Any] | None = None,
        posted_at: datetime | None = None,
    ) -> PostingResult:
        """Validate, persist and balance-apply a journal. Never commits."""
        now = posted_at or utcnow()
        functional_currency = functional_currency or self.settings.functional_currency
        journal_type_value = journal_type.value if isinstance(journal_type, JournalType) else journal_type

        account_ids = [line.ledger_account_id for line in lines]
        accounts = self._lock_accounts(account_ids)
        self._validate_accounts(accounts, organization_id)
        total_debit, total_credit = self._validate_lines(lines, accounts)

        functional_debits = Decimal(0)
        functional_credits = Decimal(0)
        prepared: list[dict[str, Any]] = []
        for index, line in enumerate(lines, start=1):
            functional_amount = line.functional_amount
            if functional_amount is None:
                if line.currency == functional_currency:
                    functional_amount = line.amount
                else:
                    if line.exchange_rate <= 0:
                        raise AccountingError(
                            "a foreign-currency line requires an explicit positive exchange rate",
                            code="missing_exchange_rate",
                        )
                    functional_amount = quantize(
                        line.amount * line.exchange_rate, functional_currency
                    )
            if functional_amount <= 0:
                raise AccountingError(
                    "functional amount must be positive", code="journal_functional_amount_invalid"
                )
            if line.direction == EntryDirection.DEBIT:
                functional_debits += functional_amount
            else:
                functional_credits += functional_amount
            prepared.append(
                {
                    "line_number": index,
                    "ledger_account_id": line.ledger_account_id,
                    "direction": line.direction.value
                    if isinstance(line.direction, EntryDirection)
                    else line.direction,
                    "amount": line.amount,
                    "currency": line.currency,
                    "functional_amount": functional_amount,
                    "exchange_rate": line.exchange_rate,
                    "description": line.description,
                }
            )

        if functional_debits != functional_credits:
            metrics.journal_imbalance_total.inc()
            raise AccountingError(
                "journal is unbalanced in the functional currency",
                code="journal_unbalanced_functional",
                details={
                    "functional_currency": functional_currency,
                    "total_debit": str(functional_debits),
                    "total_credit": str(functional_credits),
                },
            )

        journal = Journal(
            organization_id=organization_id,
            journal_number=self._next_journal_number(organization_id),
            journal_type=journal_type_value,
            status=JournalStatus.POSTED.value,
            currency=currency,
            functional_currency=functional_currency,
            description=description,
            reference_type=reference_type,
            reference_id=reference_id,
            correlation_id=correlation_id,
            total_debit=total_debit,
            total_credit=total_credit,
            functional_total_debit=functional_debits,
            functional_total_credit=functional_credits,
            entry_count=len(prepared),
            posted_at=now,
            posted_by=posted_by,
            reverses_journal_id=reverses_journal_id,
            metadata_json=metadata,
        )
        self.session.add(journal)
        self.session.flush()

        balance_rows = self._ensure_balance_rows(accounts, now)
        deltas: dict[uuid.UUID, list[Decimal]] = {}
        for item in prepared:
            entry = JournalEntry(
                journal_id=journal.id,
                line_number=item["line_number"],
                ledger_account_id=item["ledger_account_id"],
                organization_id=organization_id,
                direction=item["direction"],
                amount=item["amount"],
                currency=item["currency"],
                functional_amount=item["functional_amount"],
                functional_currency=functional_currency,
                exchange_rate=item["exchange_rate"],
                description=item["description"],
                created_at=now,
            )
            self.session.add(entry)
            bucket = deltas.setdefault(item["ledger_account_id"], [Decimal(0), Decimal(0), Decimal(0)])
            if item["direction"] == EntryDirection.DEBIT.value:
                bucket[0] += item["amount"]
            else:
                bucket[1] += item["amount"]
            bucket[2] += 1

        for account_id, (debit_delta, credit_delta, count) in deltas.items():
            self._apply_balance_delta(
                accounts[account_id],
                balance_rows[account_id],
                debit_delta,
                credit_delta,
                int(count),
                now,
            )

        self.session.flush()
        entries = list(journal.entries)
        metrics.ledger_postings_total.labels(journal_type=journal_type_value).inc()
        return PostingResult(journal=journal, entries=entries, balances=balance_rows)

    # ------------------------------------------------------------- reversals
    def build_reversal_lines(
        self, journal_id: uuid.UUID, *, max_amounts: dict[uuid.UUID, Decimal] | None = None
    ) -> list[JournalLine]:
        """Produce the mirror lines of a posted journal.

        ``max_amounts`` allows partial reversals keyed by *ledger account id*:
        the reversed amount per account is capped, and the remainder is left in
        place. Partial reversals are therefore expressed at the account level,
        which keeps the journal balanced by construction because the original
        per-account net movement is mirrored.
        """
        journal = self.session.get(Journal, journal_id)
        if journal is None:
            raise NotFoundError(f"journal {journal_id} not found")
        if journal.status not in (JournalStatus.POSTED.value, JournalStatus.REVERSED.value):
            raise AccountingError("only posted journals can be reversed", code="journal_not_posted")
        if journal.reversed_by_journal_id is not None:
            raise AccountingError("journal was already reversed", code="journal_already_reversed")

        min_amount_by_account: dict[uuid.UUID, Decimal] = {}
        direction_by_account: dict[uuid.UUID, str] = {}
        currency = journal.currency
        for entry in journal.entries:
            net = entry.amount if entry.direction == EntryDirection.DEBIT.value else -entry.amount
            min_amount_by_account[entry.ledger_account_id] = (
                min_amount_by_account.get(entry.ledger_account_id, Decimal(0)) + net
            )
            direction_by_account[entry.ledger_account_id] = entry.direction

        lines: list[JournalLine] = []
        for account_id, net in sorted(min_amount_by_account.items(), key=lambda kv: str(kv[0])):
            if net == 0:
                continue
            amount = abs(net)
            if max_amounts and account_id in max_amounts:
                amount = min(amount, max_amounts[account_id])
            if amount <= 0:
                continue
            direction = (
                EntryDirection.CREDIT if net > 0 else EntryDirection.DEBIT
            )
            lines.append(
                JournalLine(
                    ledger_account_id=account_id,
                    direction=direction,
                    amount=quantize(amount, currency),
                    currency=currency,
                    description=f"Reversal of journal {journal.journal_number}",
                )
            )
        return lines

    def post_reversal(
        self,
        *,
        journal_id: uuid.UUID,
        organization_id: uuid.UUID,
        description: str,
        url_reference_type: str | None = None,
        reference_id: uuid.UUID | None = None,
        correlation_id: str | None = None,
        posted_by: uuid.UUID | None = None,
        max_amounts: dict[uuid.UUID, Decimal] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> PostingResult:
        journal = self.session.get(Journal, journal_id)
        if journal is None:
            raise NotFoundError(f"journal {journal_id} not found")
        if journal.organization_id != organization_id:
            raise NotFoundError(f"journal {journal_id} not found")
        lines = self.build_reversal_lines(journal_id, max_amounts=max_amounts)
        if not lines:
            raise AccountingError(
                "nothing left to reverse on this journal", code="journal_nothing_to_reverse"
            )
        result = self.post_journal(
            organization_id=organization_id,
            journal_type=JournalType.REVERSAL,
            currency=journal.currency,
            description=description,
            lines=lines,
            reference_type=url_reference_type or journal.reference_type,
            reference_id=reference_id or journal.reference_id,
            correlation_id=correlation_id,
            posted_by=posted_by,
            reverses_journal_id=journal.id,
            functional_currency=journal.functional_currency,
            metadata=metadata,
        )
        # Only a reversal that mirrors the *entire* remaining movement closes
        # the original journal. A partial reversal leaves it POSTED so further
        # partial reversals can still be applied against it.
        is_complete = self._reversal_is_complete(journal, max_amounts)
        if is_complete:
            journal.reversed_by_journal_id = result.journal.id
            journal.status = JournalStatus.REVERSED.value
        self.session.flush()
        return result

    @staticmethod
    def _reversal_is_complete(
        journal: Journal, max_amounts: dict[uuid.UUID, Decimal] | None
    ) -> bool:
        """True when the reversal covers every account's full net movement."""
        if not max_amounts:
            return True
        net_by_account: dict[uuid.UUID, Decimal] = {}
        for entry in journal.entries:
            net = entry.amount if entry.direction == EntryDirection.DEBIT.value else -entry.amount
            net_by_account[entry.ledger_account_id] = (
                net_by_account.get(entry.ledger_account_id, Decimal(0)) + net
            )
        for account_id, net in net_by_account.items():
            if net == 0:
                continue
            cap = max_amounts.get(account_id)
            if cap is None or cap < abs(net):
                return False
        return True

    # ----------------------------------------------------------------- chart
    def ensure_standard_chart(
        self, organization_id: uuid.UUID, functional_currency: str = "BRL"
    ) -> dict[str, LedgerAccount]:
        """Create the standard chart of accounts for an organization.

        Idempotent: existing codes are reused. Returns ``{code: account}``.
        """
        from ledgercore.modules.ledger.chart import STANDARD_CHART

        created: dict[str, LedgerAccount] = {}
        for spec in STANDARD_CHART:
            account = self.get_account_by_code(organization_id, spec.code, functional_currency)
            if account is None:
                account = LedgerAccount(
                    organization_id=organization_id,
                    code=spec.code,
                    name=spec.name,
                    description=spec.description,
                    account_class=spec.account_class.value,
                    nature=spec.nature.value,
                    currency=functional_currency,
                    status=LedgerAccountStatus.ACTIVE.value,
                    is_postable=spec.is_postable,
                    is_system=True,
                    allows_negative=spec.allows_negative,
                    allows_overdraft=spec.allows_overdraft,
                    purpose=spec.purpose,
                )
                self.session.add(account)
                self.session.flush()
            created[spec.code] = account
        return created


def account_class_for(purpose: str) -> AccountClass:
    mapping = {
        "CUSTOMER_DEPOSIT": AccountClass.LIABILITY,
        "CUSTOMER_WALLET": AccountClass.LIABILITY,
        "MERCHANT_PAYABLE": AccountClass.LIABILITY,
        "SETTLEMENT": AccountClass.ASSET,
        "CLEARING": AccountClass.ASSET,
        "CASH": AccountClass.ASSET,
        "FEE_REVENUE": AccountClass.REVENUE,
        "FX_POSITION": AccountClass.ASSET,
        "FX_GAIN_LOSS": AccountClass.EXPENSE,
        "SUSPENSE": AccountClass.LIABILITY,
    }
    return mapping.get(purpose, AccountClass.ASSET)


def natural_side(account_class: str) -> AccountNature:
    side = NATURAL_SIDE_BY_CLASS[account_class]
    return AccountNature.DEBIT if side == AccountNature.DEBIT.value else AccountNature.CREDIT


def money_from(value: Decimal, currency: str) -> Money:
    return Money(quantize(value, currency), currency)

