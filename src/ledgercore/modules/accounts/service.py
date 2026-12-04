"""Account service: creation, ledger provisioning and statements."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import (
    Account,
    AccountHolder,
    AccountProduct,
    AccountStatus,
    AccountStatusHistory,
    AccountType,
    HolderType,
)
from ledgercore.modules.balances.service import BalanceService
from ledgercore.modules.ledger.models import (
    AccountClass,
    AccountNature,
    EntryDirection,
    Journal,
    JournalEntry,
    LedgerAccount,
    LedgerAccountStatus,
)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import ConflictError, NotFoundError, ValidationError
from ledgercore.shared.money import quantize

#: Which ledger class backs each customer account type. Customer balances are
#: liabilities of the institution (ADR-002), never assets.
LEDGER_CLASS_BY_ACCOUNT_TYPE: dict[str, AccountClass] = {
    AccountType.CHECKING.value: AccountClass.LIABILITY,
    AccountType.SAVINGS.value: AccountClass.LIABILITY,
    AccountType.WALLET.value: AccountClass.LIABILITY,
    AccountType.MERCHANT.value: AccountClass.LIABILITY,
    AccountType.INTERNAL.value: AccountClass.ASSET,
    AccountType.CLEARING.value: AccountClass.ASSET,
}

LEDGER_PURPOSE_BY_ACCOUNT_TYPE: dict[str, str] = {
    AccountType.CHECKING.value: "CUSTOMER_DEPOSIT",
    AccountType.SAVINGS.value: "CUSTOMER_DEPOSIT",
    AccountType.WALLET.value: "CUSTOMER_WALLET",
    AccountType.MERCHANT.value: "MERCHANT_PAYABLE",
    AccountType.INTERNAL.value: "SETTLEMENT",
    AccountType.CLEARING.value: "CLEARING",
}


@dataclass(slots=True)
class StatementLine:
    entry_id: uuid.UUID
    journal_id: uuid.UUID
    journal_number: int
    journal_type: str
    direction: str
    amount: Decimal
    currency: str
    description: str | None
    occurred_at: object
    running_balance: Decimal


@dataclass(slots=True)
class Statement:
    account_id: uuid.UUID
    account_number: str
    currency: str
    opening_balance: Decimal
    closing_balance: Decimal
    total_debits: Decimal
    total_credits: Decimal
    lines: list[StatementLine]
    page: int
    page_size: int
    total: int


class AccountService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.balances = BalanceService(session, self.settings)

    # ------------------------------------------------------------------ reads
    def get(self, account_id: uuid.UUID, organization_id: uuid.UUID) -> Account:
        account = self.session.get(Account, account_id)
        if account is None or account.organization_id != organization_id:
            raise NotFoundError(f"account {account_id} not found")
        return account

    def get_by_number(self, account_number: str) -> Account | None:
        return self.session.execute(
            select(Account).where(Account.account_number == account_number)
        ).scalar_one_or_none()

    def list_accounts(
        self,
        *,
        organization_id: uuid.UUID,
        status: str | None = None,
        account_type: str | None = None,
        currency: str | None = None,
        holder_user_id: uuid.UUID | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[Account], int]:
        conditions = [Account.organization_id == organization_id]
        if status:
            conditions.append(Account.status == status)
        if account_type:
            conditions.append(Account.account_type == account_type)
        if currency:
            conditions.append(Account.currency == currency)
        if holder_user_id is not None:
            conditions.append(
                Account.id.in_(
                    select(AccountHolder.account_id).where(AccountHolder.user_id == holder_user_id)
                )
            )
        total = self.session.execute(select(func.count(Account.id)).where(*conditions)).scalar_one()
        rows = list(
            self.session.execute(
                select(Account)
                .where(*conditions)
                .order_by(Account.created_at.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        return rows, int(total)

    # ----------------------------------------------------------------- create
    def create(
        self,
        *,
        organization_id: uuid.UUID,
        account_type: AccountType | str,
        currency: str,
        display_name: str,
        product_code: str | None = None,
        holder_user_id: uuid.UUID | None = None,
        holder_name: str | None = None,
        holder_type: HolderType = HolderType.INDIVIDUAL,
        document_number: str | None = None,
        allows_overdraft: bool = False,
        overdraft_limit: Decimal | None = None,
        per_transaction_limit: Decimal | None = None,
        daily_limit: Decimal | None = None,
        monthly_limit: Decimal | None = None,
        created_by: uuid.UUID | None = None,
    ) -> Account:
        type_value = account_type.value if isinstance(account_type, AccountType) else account_type
        if type_value not in LEDGER_CLASS_BY_ACCOUNT_TYPE:
            raise ValidationError(f"unsupported account type {type_value}", code="invalid_account_type")

        product = None
        if product_code:
            product = self.session.execute(
                select(AccountProduct).where(
                    AccountProduct.code == product_code,
                    AccountProduct.organization_id.in_((organization_id, None)),
                )
            ).scalar_one_or_none()
            if product is None:
                raise NotFoundError(f"account product {product_code} not found")
            if product.currency != currency:
                raise ValidationError(
                    f"product is denominated in {product.currency}", code="product_currency_mismatch"
                )
            allows_overdraft = allows_overdraft or product.allows_overdraft
            if overdraft_limit is None:
                overdraft_limit = product.overdraft_limit
            if per_transaction_limit is None:
                per_transaction_limit = product.per_transaction_limit
            if daily_limit is None:
                daily_limit = product.daily_limit
            if monthly_limit is None:
                monthly_limit = product.monthly_limit

        account_number = self._generate_account_number()
        account = Account(
            organization_id=organization_id,
            product_id=product.id if product else None,
            account_number=account_number,
            display_name=display_name.strip(),
            account_type=type_value,
            status=AccountStatus.ACTIVE.value,
            currency=currency,
            functional_currency=self.settings.functional_currency,
            allows_overdraft=allows_overdraft,
            overdraft_limit=quantize(overdraft_limit, currency) if overdraft_limit is not None else None,
            per_transaction_limit=(
                quantize(per_transaction_limit, currency) if per_transaction_limit is not None else None
            ),
            daily_limit=quantize(daily_limit, currency) if daily_limit is not None else None,
            monthly_limit=quantize(monthly_limit, currency) if monthly_limit is not None else None,
            opened_at=utcnow(),
        )
        self.session.add(account)
        self.session.flush()

        ledger_account = self._provision_ledger_account(account)
        account.ledger_account_id = ledger_account.id

        if holder_name or holder_user_id:
            self.session.add(
                AccountHolder(
                    account_id=account.id,
                    holder_type=holder_type.value if isinstance(holder_type, HolderType) else holder_type,
                    user_id=holder_user_id,
                    organization_id=organization_id,
                    name=holder_name or display_name,
                    document_number=document_number,
                    is_primary=True,
                )
            )
        self.session.add(
            AccountStatusHistory(
                account_id=account.id,
                previous_status=None,
                new_status=AccountStatus.ACTIVE.value,
                reason="account opened",
                changed_by=created_by,
                changed_at=utcnow(),
            )
        )
        self.balances.ensure(account)
        self.session.flush()

        enqueue_event(
            self.session,
            event_type=EventType.ACCOUNT_CREATED,
            aggregate_type="account",
            aggregate_id=account.id,
            organization_id=organization_id,
            payload={
                "account_id": account.id,
                "account_number": account.account_number,
                "account_type": account.account_type,
                "currency": account.currency,
                "status": account.status,
                "ledger_account_id": ledger_account.id,
            },
            settings=self.settings,
        )
        return account

    def _generate_account_number(self) -> str:
        import secrets

        for _ in range(10):
            candidate = f"LC{secrets.randbelow(10**12):012d}"
            if self.get_by_number(candidate) is None:
                return candidate
        raise ConflictError(  # pragma: no cover - collision practically impossible
            "could not allocate a unique account number", code="account_number_exhausted"
        )

    def _provision_ledger_account(self, account: Account) -> LedgerAccount:
        account_class = LEDGER_CLASS_BY_ACCOUNT_TYPE[account.account_type]
        nature = (
            AccountNature.DEBIT
            if account_class in (AccountClass.ASSET, AccountClass.EXPENSE)
            else AccountNature.CREDIT
        )
        code = f"{account.account_number}"
        ledger_account = LedgerAccount(
            organization_id=account.organization_id,
            code=code,
            name=f"{account.display_name} ({account.account_number})",
            description=f"Ledger mirror of account {account.account_number}",
            account_class=account_class.value,
            nature=nature.value,
            currency=account.currency,
            status=LedgerAccountStatus.ACTIVE.value,
            is_postable=True,
            is_system=False,
            allows_negative=False,
            allows_overdraft=account.allows_overdraft,
            overdraft_limit=account.overdraft_limit,
            purpose=LEDGER_PURPOSE_BY_ACCOUNT_TYPE[account.account_type],
        )
        self.session.add(ledger_account)
        self.session.flush()
        return ledger_account

    # ---------------------------------------------------------------- status
    def change_status(
        self,
        *,
        account_id: uuid.UUID,
        organization_id: uuid.UUID,
        status: AccountStatus,
        reason: str,
        actor_id: uuid.UUID | None = None,
    ) -> Account:
        account = self.get(account_id, organization_id)
        if account.status == status.value:
            return account
        if account.status == AccountStatus.CLOSED.value:
            raise ConflictError("a closed account cannot be reopened", code="account_closed")
        if status == AccountStatus.CLOSED:
            self._assert_closable(account)
        previous = account.status
        account.status = status.value
        account.version += 1
        if status == AccountStatus.CLOSED:
            account.closed_at = utcnow()
        account.status_reason = reason[:300]
        self.session.add(
            AccountStatusHistory(
                account_id=account.id,
                previous_status=previous,
                new_status=status.value,
                reason=reason[:300],
                changed_by=actor_id,
                changed_at=utcnow(),
            )
        )
        ledger_account = (
            self.session.get(LedgerAccount, account.ledger_account_id)
            if account.ledger_account_id
            else None
        )
        if ledger_account is not None:
            ledger_account.status = (
                LedgerAccountStatus.CLOSED.value
                if status == AccountStatus.CLOSED
                else LedgerAccountStatus.SUSPENDED.value
                if status in (AccountStatus.SUSPENDED, AccountStatus.BLOCKED)
                else LedgerAccountStatus.ACTIVE.value
            )
        self.session.flush()
        enqueue_event(
            self.session,
            event_type=(
                EventType.ACCOUNT_CLOSED if status == AccountStatus.CLOSED else EventType.ACCOUNT_STATUS_CHANGED
            ),
            aggregate_type="account",
            aggregate_id=account.id,
            organization_id=organization_id,
            payload={
                "account_id": account.id,
                "previous_status": previous,
                "status": account.status,
                "reason": reason,
            },
            settings=self.settings,
        )
        return account

    def _assert_closable(self, account: Account) -> None:
        balance = self.balances.find(account.id)
        if balance is not None:
            if balance.ledger_balance != 0:
                raise ConflictError(
                    "an account with a non-zero balance cannot be closed",
                    code="account_not_closable",
                    details={"ledger_balance": str(balance.ledger_balance)},
                )
            if balance.reserved_amount != 0:
                raise ConflictError(
                    "an account with active reservations cannot be closed",
                    code="account_not_closable",
                    details={"reserved": str(balance.reserved_amount)},
                )

    # --------------------------------------------------------------- balance
    def balance(self, account_id: uuid.UUID, organization_id: uuid.UUID):
        account = self.get(account_id, organization_id)
        return self.balances.summary(account)

    # ------------------------------------------------------------- statement
    def statement(
        self,
        *,
        account_id: uuid.UUID,
        organization_id: uuid.UUID,
        limit: int = 50,
        offset: int = 0,
        date_from=None,
        date_to=None,
    ) -> Statement:
        account = self.get(account_id, organization_id)
        if account.ledger_account_id is None:
            raise ConflictError("account has no ledger account", code="account_without_ledger")

        base_conditions = [
            JournalEntry.ledger_account_id == account.ledger_account_id,
            Journal.status.in_(("POSTED", "REVERSED")),
        ]
        if date_from is not None:
            base_conditions.append(JournalEntry.created_at >= date_from)
        if date_to is not None:
            base_conditions.append(JournalEntry.created_at <= date_to)

        # Opening balance = net movement strictly before the window. When no
        # lower bound is given the window starts at the beginning of time, so
        # the opening balance must be zero â€” otherwise every entry would be
        # counted twice (once in the opening, once in the running total).
        opening = Decimal(0)
        if date_from is not None:
            opening_conditions = [
                JournalEntry.ledger_account_id == account.ledger_account_id,
                Journal.status.in_(("POSTED", "REVERSED")),
                JournalEntry.created_at < date_from,
            ]
            opening_rows = self.session.execute(
                select(JournalEntry.direction, func.sum(JournalEntry.amount))
                .join(Journal, Journal.id == JournalEntry.journal_id)
                .where(*opening_conditions)
                .group_by(JournalEntry.direction)
            ).all()
            opening_debits = next(
                (Decimal(row[1]) for row in opening_rows if row[0] == "DEBIT"), Decimal(0)
            )
            opening_credits = next(
                (Decimal(row[1]) for row in opening_rows if row[0] == "CREDIT"), Decimal(0)
            )
            if account.account_type in (AccountType.INTERNAL.value, AccountType.CLEARING.value):
                opening = opening_debits - opening_credits
            else:
                opening = opening_credits - opening_debits

        credit_normal = account.account_type not in (
            AccountType.INTERNAL.value,
            AccountType.CLEARING.value,
        )

        totals = self.session.execute(
            select(JournalEntry.direction, func.sum(JournalEntry.amount))
            .join(Journal, Journal.id == JournalEntry.journal_id)
            .where(*base_conditions)
            .group_by(JournalEntry.direction)
        ).all()
        total_debits = next((Decimal(row[1]) for row in totals if row[0] == "DEBIT"), Decimal(0))
        total_credits = next((Decimal(row[1]) for row in totals if row[0] == "CREDIT"), Decimal(0))
        total_lines = self.session.execute(
            select(func.count(JournalEntry.id))
            .join(Journal, Journal.id == JournalEntry.journal_id)
            .where(*base_conditions)
        ).scalar_one()

        rows = self.session.execute(
            select(JournalEntry, Journal)
            .join(Journal, Journal.id == JournalEntry.journal_id)
            .where(*base_conditions)
            .order_by(JournalEntry.created_at, JournalEntry.line_number)
            .limit(limit)
            .offset(offset)
        ).all()

        running = opening
        lines: list[StatementLine] = []
        for entry, journal in rows:
            signed = entry.amount if entry.direction == EntryDirection.CREDIT.value else -entry.amount
            # Credit-normal accounts (customer liabilities) increase on credit;
            # debit-normal accounts (internal/clearing) increase on debit.
            running += signed if credit_normal else -signed
            lines.append(
                StatementLine(
                    entry_id=entry.id,
                    journal_id=journal.id,
                    journal_number=journal.journal_number,
                    journal_type=journal.journal_type,
                    direction=entry.direction,
                    amount=entry.amount,
                    currency=entry.currency,
                    description=entry.description or journal.description,
                    occurred_at=entry.created_at,
                    running_balance=running,
                )
            )

        closing = running if lines else opening
        return Statement(
            account_id=account.id,
            account_number=account.account_number,
            currency=account.currency,
            opening_balance=opening,
            closing_balance=closing,
            total_debits=total_debits,
            total_credits=total_credits,
            lines=lines,
            page=(offset // limit) + 1 if limit else 1,
            page_size=limit,
            total=int(total_lines),
        )

    # -------------------------------------------------------------- products
    def create_product(
        self,
        *,
        organization_id: uuid.UUID | None,
        code: str,
        name: str,
        account_type: AccountType | str,
        currency: str,
        allows_overdraft: bool = False,
        overdraft_limit: Decimal | None = None,
        per_transaction_limit: Decimal | None = None,
        daily_limit: Decimal | None = None,
        monthly_limit: Decimal | None = None,
        fee_rule_code: str | None = None,
    ) -> AccountProduct:
        product = AccountProduct(
            organization_id=organization_id,
            code=code,
            name=name,
            account_type=(
                account_type.value if isinstance(account_type, AccountType) else account_type
            ),
            currency=currency,
            allows_overdraft=allows_overdraft,
            overdraft_limit=overdraft_limit,
            per_transaction_limit=per_transaction_limit,
            daily_limit=daily_limit,
            monthly_limit=monthly_limit,
            fee_rule_code=fee_rule_code,
            is_active=True,
        )
        self.session.add(product)
        self.session.flush()
        return product

    # ---------------------------------------------------------------- ledger
    def ledger_balance_from_entries(self, account: Account) -> Decimal:
        """Recompute the natural balance straight from journal entries."""
        if account.ledger_account_id is None:
            return Decimal(0)
        ledger_account = self.session.get(LedgerAccount, account.ledger_account_id)
        if ledger_account is None:
            return Decimal(0)
        debit, credit = self.session.execute(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (JournalEntry.direction == "DEBIT", JournalEntry.amount), else_=0
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (JournalEntry.direction == "CREDIT", JournalEntry.amount), else_=0
                        )
                    ),
                    0,
                ),
            ).where(JournalEntry.ledger_account_id == ledger_account.id)
        ).one()
        if ledger_account.nature == AccountNature.DEBIT.value:
            return Decimal(debit) - Decimal(credit)
        return Decimal(credit) - Decimal(debit)

    def verify_balance(self, account_id: uuid.UUID, organization_id: uuid.UUID) -> tuple[bool, Decimal, Decimal]:
        account = self.get(account_id, organization_id)
        derived = self.ledger_balance_from_entries(account)
        projection = self.balances.ensure(account)
        return projection.ledger_balance == derived, projection.ledger_balance, derived

