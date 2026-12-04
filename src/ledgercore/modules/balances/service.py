"""Balance projection service.

Concurrency rule: every mutation locks the ``customer_balances`` row with
``SELECT ... FOR UPDATE`` and recomputes ``available_balance`` from its
components, so the derived value can never be written independently and
drift. Reservation and posting both go through this single path.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import Account
from ledgercore.modules.balances.models import BalanceHistory, CustomerBalance
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.exceptions import ConflictError, ValidationError
from ledgercore.shared.money import quantize

_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class BalanceSummary:
    account_id: uuid.UUID
    currency: str
    ledger_balance: Decimal
    reserved_amount: Decimal
    blocked_amount: Decimal
    pending_amount: Decimal
    available_balance: Decimal
    version: int
    last_entry_at: datetime | None
    as_of: datetime


class BalanceService:
    """Reads and maintains the customer balance projection."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ------------------------------------------------------------------ read
    def find(self, account_id: uuid.UUID, *, for_update: bool = False) -> CustomerBalance | None:
        stmt = select(CustomerBalance).where(CustomerBalance.account_id == account_id)
        if for_update:
            stmt = stmt.with_for_update()
        return self.session.execute(stmt).scalar_one_or_none()

    def ensure(self, account: Account, *, for_update: bool = False) -> CustomerBalance:
        row = self.find(account.id, for_update=for_update)
        if row is not None:
            return row
        now = utcnow()
        row = CustomerBalance(
            account_id=account.id,
            organization_id=account.organization_id,
            currency=account.currency,
            ledger_balance=_ZERO,
            reserved_amount=_ZERO,
            blocked_amount=_ZERO,
            pending_amount=_ZERO,
            available_balance=_ZERO,
            version=0,
            last_entry_at=None,
            updated_at=now,
        )
        self.session.add(row)
        self.session.flush()
        if for_update:
            locked = self.find(account.id, for_update=True)
            if locked is not None:
                return locked
        return row

    def summary(self, account: Account) -> BalanceSummary:
        row = self.ensure(account)
        return BalanceSummary(
            account_id=account.id,
            currency=account.currency,
            ledger_balance=row.ledger_balance,
            reserved_amount=row.reserved_amount,
            blocked_amount=row.blocked_amount,
            pending_amount=row.pending_amount,
            available_balance=row.available_balance,
            version=row.version,
            last_entry_at=row.last_entry_at,
            as_of=utcnow(),
        )

    # --------------------------------------------------------------- mutation
    @staticmethod
    def _recompute(row: CustomerBalance) -> None:
        # Derived field kept in lock-step with its inputs.
        row.available_balance = row.ledger_balance - row.reserved_amount - row.blocked_amount

    def apply(
        self,
        account: Account,
        *,
        ledger_delta: Decimal = _ZERO,
        reserved_delta: Decimal = _ZERO,
        blocked_delta: Decimal = _ZERO,
        pending_delta: Decimal = _ZERO,
        change_type: str,
        reference_type: str | None = None,
        reference_id: uuid.UUID | None = None,
        journal_id: uuid.UUID | None = None,
        description: str | None = None,
        metadata: dict | None = None,
        occurred_at: datetime | None = None,
        allow_negative_reserved: bool = False,
    ) -> CustomerBalance:
        """Apply deltas atomically and append a history row.

        The row is locked first; the resulting balance is computed from the
        *locked* values, which is what makes concurrent transfers safe: two
        parallel debits serialize on this row and the second one sees the
        first one's committed effect.
        """
        now = occurred_at or utcnow()
        row = self.ensure(account, for_update=True)

        new_ledger = row.ledger_balance + ledger_delta
        new_reserved = row.reserved_amount + reserved_delta
        new_blocked = row.blocked_amount + blocked_delta
        new_pending = row.pending_amount + pending_delta

        if new_ledger < 0:
            raise ValidationError(
                "balance projection cannot become negative",
                code="balance_negative_projection",
                details={"account_id": str(account.id), "ledger_balance": str(new_ledger)},
            )
        if new_reserved < 0 and not allow_negative_reserved:
            raise ConflictError(
                "reserved amount would become negative",
                code="reserved_negative",
                details={"account_id": str(account.id), "reserved": str(new_reserved)},
            )
        if new_blocked < 0:
            raise ConflictError(
                "blocked amount would become negative",
                code="blocked_negative",
                details={"account_id": str(account.id)},
            )
        if new_pending < 0:
            raise ConflictError("pending amount would become negative", code="pending_negative")

        row.ledger_balance = quantize(new_ledger, account.currency)
        row.reserved_amount = quantize(new_reserved, account.currency)
        row.blocked_amount = quantize(new_blocked, account.currency)
        row.pending_amount = quantize(new_pending, account.currency)
        self._recompute(row)
        row.version += 1
        if ledger_delta != 0:
            row.last_entry_at = now
        row.updated_at = now

        if row.available_balance < 0:
            raise ValidationError(
                "operation would overdraw the available balance",
                code="insufficient_available_balance",
                details={
                    "account_id": str(account.id),
                    "available_balance": str(row.available_balance),
                    "requested": str(abs(ledger_delta) if ledger_delta < 0 else abs(reserved_delta)),
                    "currency": account.currency,
                },
            )

        self.session.add(
            BalanceHistory(
                account_id=account.id,
                organization_id=account.organization_id,
                currency=account.currency,
                change_type=change_type,
                ledger_delta=ledger_delta,
                reserved_delta=reserved_delta,
                blocked_delta=blocked_delta,
                ledger_balance_after=row.ledger_balance,
                available_balance_after=row.available_balance,
                reference_type=reference_type,
                reference_id=reference_id,
                journal_id=journal_id,
                description=description,
                occurred_at=now,
                metadata_json=metadata,
            )
        )
        self.session.flush()
        return row

    def verify_against_ledger(
        self, account: Account, ledger_natural_balance: Decimal
    ) -> tuple[bool, Decimal]:
        """Compare the projection with a ledger-derived balance."""
        row = self.ensure(account)
        drift = row.ledger_balance - ledger_natural_balance
        consistent = drift == 0
        row.reconciled_at = utcnow()
        if not consistent:
            row.drift_detected_at = utcnow()
            row.drift_amount = drift
        return consistent, drift
