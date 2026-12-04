"""Transaction service: transfers, deposits, withdrawals and lifecycle.

Every operation follows the same discipline:

1. Resolve and validate the accounts (tenant-scoped, operable, same currency
   unless an FX leg is explicitly requested).
2. Optionally reserve/lock the balance projection row.
3. Post the balanced journal through :class:`LedgerService`.
4. Update the balance projection.
5. Transition the transaction state through the state machine.
6. Append the outbox event.

Steps 1-6 run inside one database transaction owned by the caller, so a
failure anywhere leaves no partial effect (ACID, ADR-003).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import Account, AccountStatus, AccountType
from ledgercore.modules.balances.service import BalanceService
from ledgercore.modules.ledger.models import (
    EntryDirection,
    Journal,
    JournalType,
    LedgerAccount,
)
from ledgercore.modules.ledger.service import JournalLine, LedgerService
from ledgercore.modules.transactions.models import (
    ALLOWED_TRANSITIONS,
    Transaction,
    TransactionEvent,
    TransactionStatus,
    TransactionType,
)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import (
    ConflictError,
    InvalidStateTransitionError,
    NotFoundError,
    ValidationError,
)
from ledgercore.shared.money import Money, quantize
from ledgercore.shared.observability.metrics import metrics


@dataclass(slots=True)
class TransferResult:
    transaction: Transaction
    journal: Journal


class TransactionService:
    """Business-level money movement."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.ledger = LedgerService(session, self.settings)
        self.balances = BalanceService(session, self.settings)

    # ---------------------------------------------------------------- lookups
    def get_account(self, account_id: uuid.UUID, organization_id: uuid.UUID) -> Account:
        account = self.session.get(Account, account_id)
        if account is None or account.organization_id != organization_id:
            # Tenant isolation: a foreign account is indistinguishable from a
            # missing one (no existence oracle across organizations).
            raise NotFoundError(f"account {account_id} not found")
        return account

    def get_transaction(self, transaction_id: uuid.UUID, organization_id: uuid.UUID) -> Transaction:
        tx = self.session.get(Transaction, transaction_id)
        if tx is None or tx.organization_id != organization_id:
            raise NotFoundError(f"transaction {transaction_id} not found")
        return tx

    def _ledger_account_for(self, account: Account) -> LedgerAccount:
        if account.ledger_account_id is None:
            raise ValidationError(
                "account has no linked ledger account; it cannot move funds",
                code="account_without_ledger",
                details={"account_id": str(account.id)},
            )
        ledger_account = self.session.get(LedgerAccount, account.ledger_account_id)
        if ledger_account is None:
            raise NotFoundError(f"ledger account for account {account.id} not found")
        return ledger_account

    # -------------------------------------------------------------- state mgmt
    def transition(
        self,
        tx: Transaction,
        to_status: TransactionStatus,
        *,
        event_type: str,
        reason: str | None = None,
        actor_id: uuid.UUID | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Transaction:
        """Apply a validated state transition and append an event row."""
        from_status = tx.status
        target = to_status.value
        allowed = ALLOWED_TRANSITIONS.get(from_status, frozenset())
        if target not in allowed:
            raise InvalidStateTransitionError(
                f"illegal transaction transition {from_status} -> {target}",
                details={"from": from_status, "to": target},
            )
        tx.status = target
        now = utcnow()
        if target == TransactionStatus.COMPLETED.value:
            tx.completed_at = now
        elif target == TransactionStatus.FAILED.value:
            tx.failed_at = now
        elif target in (TransactionStatus.REVERSED.value, TransactionStatus.PARTIALLY_REVERSED.value):
            tx.reversed_at = now
        sequence = len(tx.events) + 1
        tx.events.append(
            TransactionEvent(
                transaction_id=tx.id,
                organization_id=tx.organization_id,
                sequence=sequence,
                event_type=event_type,
                from_status=from_status,
                to_status=target,
                actor_id=actor_id,
                reason=reason,
                occurred_at=now,
                payload=payload,
            )
        )
        self.session.flush()
        return tx

    def build_transaction(
        self,
        *,
        organization_id: uuid.UUID,
        transaction_type: TransactionType,
        amount: Money,
        source_account_id: uuid.UUID | None,
        destination_account_id: uuid.UUID | None,
        description: str | None,
        created_by: uuid.UUID | None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        functional_amount: Money | None = None,
        exchange_rate: Decimal = Decimal(1),
        destination_amount: Money | None = None,
        fee_amount: Money | None = None,
        scheduled_for: datetime | None = None,
    ) -> Transaction:
        reference = f"TX-{uuid.uuid4().hex[:20].upper()}"
        functional_amount = functional_amount or amount
        # A fee is only subtractable from the principal when both are expressed
        # in the same currency: a USD fee must never be netted off a BRL amount.
        net_amount = amount.amount
        if fee_amount is not None and fee_amount.currency == amount.currency:
            net_amount = (amount - fee_amount).amount
        tx = Transaction(
            organization_id=organization_id,
            reference=reference,
            transaction_type=transaction_type.value,
            status=TransactionStatus.PENDING.value,
            source_account_id=source_account_id,
            destination_account_id=destination_account_id,
            amount=amount.amount,
            currency=amount.currency,
            functional_amount=functional_amount.amount,
            functional_currency=functional_amount.currency,
            exchange_rate=exchange_rate,
            destination_amount=destination_amount.amount if destination_amount else None,
            destination_currency=destination_amount.currency if destination_amount else None,
            fee_amount=fee_amount.amount if fee_amount else Decimal(0),
            net_amount=net_amount,
            description=description,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            created_by=created_by,
            scheduled_for=scheduled_for,
        )
        self.session.add(tx)
        self.session.flush()
        tx.events.append(
            TransactionEvent(
                transaction_id=tx.id,
                organization_id=organization_id,
                sequence=1,
                event_type="transaction.created",
                from_status=None,
                to_status=TransactionStatus.PENDING.value,
                actor_id=created_by,
                reason=None,
                occurred_at=utcnow(),
                payload={"amount": str(amount.amount), "currency": amount.currency},
            )
        )
        self.session.flush()
        enqueue_event(
            self.session,
            event_type=EventType.TRANSACTION_CREATED,
            aggregate_type="transaction",
            aggregate_id=tx.id,
            organization_id=organization_id,
            payload={
                "transaction_id": tx.id,
                "reference": reference,
                "transaction_type": tx.transaction_type,
                "amount": tx.amount,
                "currency": tx.currency,
                "status": TransactionStatus.PENDING.value,
            },
            settings=self.settings,
        )
        return tx

    # ---------------------------------------------------------------- transfer
    def create_transfer(
        self,
        *,
        organization_id: uuid.UUID,
        source_account_id: uuid.UUID,
        destination_account_id: uuid.UUID,
        amount: Decimal,
        currency: str,
        description: str | None = None,
        created_by: uuid.UUID | None = None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        scheduled_for: datetime | None = None,
        execute_now: bool = True,
    ) -> TransferResult:
        """Move value between two accounts of the same organization."""
        if source_account_id == destination_account_id:
            raise ValidationError(
                "source and destination accounts must differ", code="same_account_transfer"
            )
        source = self.get_account(source_account_id, organization_id)
        destination = self.get_account(destination_account_id, organization_id)

        money = Money(quantize(amount, currency), currency)
        if not money.is_positive():
            raise ValidationError("transfer amount must be positive", code="amount_not_positive")
        if source.currency != money.currency:
            raise ValidationError(
                f"source account is denominated in {source.currency}, transfer is in {money.currency}",
                code="currency_mismatch",
                details={"account_currency": source.currency, "request_currency": money.currency},
            )
        if destination.currency != money.currency:
            raise ValidationError(
                "cross-currency transfers must be executed through the FX conversion endpoint",
                code="cross_currency_transfer_requires_fx",
                details={"source": source.currency, "destination": destination.currency},
            )
        self._assert_operable(source, "source", debit=True)
        self._assert_operable(destination, "destination", debit=False)

        transaction_type = (
            TransactionType.INTERNAL_TRANSFER
            if AccountType.INTERNAL.value not in (source.account_type, destination.account_type)
            else TransactionType.TRANSFER
        )

        tx = self.build_transaction(
            organization_id=organization_id,
            transaction_type=transaction_type,
            amount=money,
            source_account_id=source.id,
            destination_account_id=destination.id,
            description=description,
            created_by=created_by,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            scheduled_for=scheduled_for,
        )

        if scheduled_for is not None and scheduled_for > utcnow():
            self.transition(
                tx,
                TransactionStatus.PENDING,
                event_type="transaction.scheduled",
                reason=f"scheduled for {scheduled_for.isoformat()}",
                actor_id=created_by,
            )
            enqueue_event(
                self.session,
                event_type=EventType.TRANSACTION_SCHEDULED,
                aggregate_type="transaction",
                aggregate_id=tx.id,
                organization_id=organization_id,
                payload={"transaction_id": tx.id, "scheduled_for": scheduled_for},
                available_at=scheduled_for,
                settings=self.settings,
            )
            return TransferResult(transaction=tx, journal=None)  # type: ignore[arg-type]

        if not execute_now:
            return TransferResult(transaction=tx, journal=None)  # type: ignore[arg-type]

        return self._execute_transfer(tx, source, destination, money, created_by)

    def _assert_operable(self, account: Account, role: str, *, debit: bool) -> None:
        status = account.status
        if status == AccountStatus.CLOSED.value:
            raise ValidationError(
                f"{role} account is closed",
                code="account_closed",
                details={"account_id": str(account.id), "role": role},
            )
        if status == AccountStatus.BLOCKED.value:
            raise ValidationError(
                f"{role} account is blocked",
                code="account_blocked",
                details={"account_id": str(account.id), "role": role},
            )
        if debit and status != AccountStatus.ACTIVE.value:
            raise ValidationError(
                f"{role} account is not active ({status}) and cannot be debited",
                code="account_not_operable",
                details={"account_id": str(account.id), "status": status, "role": role},
            )
        if not debit and status not in AccountStatus.fundable():
            raise ValidationError(
                f"{role} account cannot receive funds in status {status}",
                code="account_not_fundable",
                details={"account_id": str(account.id), "status": status, "role": role},
            )

    def _execute_transfer(
        self,
        tx: Transaction,
        source: Account,
        destination: Account,
        money: Money,
        created_by: uuid.UUID | None,
    ) -> TransferResult:
        source_ledger = self._ledger_account_for(source)
        destination_ledger = self._ledger_account_for(destination)

        self.transition(
            tx,
            TransactionStatus.PROCESSING,
            event_type="transaction.processing",
            actor_id=created_by,
        )

        lines = [
            JournalLine(
                ledger_account_id=source_ledger.id,
                direction=EntryDirection.DEBIT,
                amount=money.amount,
                currency=money.currency,
                description=f"Transfer out {tx.reference}",
            ),
            JournalLine(
                ledger_account_id=destination_ledger.id,
                direction=EntryDirection.CREDIT,
                amount=money.amount,
                currency=money.currency,
                description=f"Transfer in {tx.reference}",
            ),
        ]
        result = self.ledger.post_journal(
            organization_id=tx.organization_id,
            journal_type=JournalType.TRANSFER,
            currency=money.currency,
            description=f"Transfer {tx.reference}",
            lines=lines,
            reference_type="transaction",
            reference_id=tx.id,
            correlation_id=tx.correlation_id,
            posted_by=created_by,
        )
        tx.journal_id = result.journal.id

        self.balances.apply(
            source,
            ledger_delta=-money.amount,
            change_type="TRANSFER_DEBIT",
            reference_type="transaction",
            reference_id=tx.id,
            journal_id=result.journal.id,
            description=f"Transfer to {destination.account_number}",
        )
        self.balances.apply(
            destination,
            ledger_delta=money.amount,
            change_type="TRANSFER_CREDIT",
            reference_type="transaction",
            reference_id=tx.id,
            journal_id=result.journal.id,
            description=f"Transfer from {source.account_number}",
        )

        self.transition(
            tx,
            TransactionStatus.COMPLETED,
            event_type="transaction.completed",
            actor_id=created_by,
            payload={"journal_id": str(result.journal.id)},
        )
        metrics.transactions_total.labels(
            type=tx.transaction_type, status=TransactionStatus.COMPLETED.value
        ).inc()
        enqueue_event(
            self.session,
            event_type=EventType.TRANSACTION_COMPLETED,
            aggregate_type="transaction",
            aggregate_id=tx.id,
            organization_id=tx.organization_id,
            payload={
                "transaction_id": tx.id,
                "reference": tx.reference,
                "amount": tx.amount,
                "currency": tx.currency,
                "source_account_id": tx.source_account_id,
                "destination_account_id": tx.destination_account_id,
                "journal_id": result.journal.id,
            },
            settings=self.settings,
        )
        return TransferResult(transaction=tx, journal=result.journal)

    # ----------------------------------------------------------------- deposit
    def create_deposit(
        self,
        *,
        organization_id: uuid.UUID,
        account_id: uuid.UUID,
        amount: Decimal,
        currency: str,
        description: str | None = None,
        created_by: uuid.UUID | None = None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        external_reference: str | None = None,
    ) -> TransferResult:
        """Simulated inbound funding: cash/clearing â†’ customer account."""
        account = self.get_account(account_id, organization_id)
        money = Money(quantize(amount, currency), currency)
        if not money.is_positive():
            raise ValidationError("deposit amount must be positive", code="amount_not_positive")
        if account.currency != money.currency:
            raise ValidationError(
                "deposit currency must match the account currency", code="currency_mismatch"
            )
        self._assert_operable(account, "destination", debit=False)

        cash_ledger = self._system_ledger_account(organization_id, "1010", money.currency)
        account_ledger = self._ledger_account_for(account)

        tx = self.build_transaction(
            organization_id=organization_id,
            transaction_type=TransactionType.DEPOSIT,
            amount=money,
            source_account_id=None,
            destination_account_id=account.id,
            description=description or "Simulated deposit",
            created_by=created_by,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
        self.transition(tx, TransactionStatus.PROCESSING, event_type="transaction.processing")

        result = self.ledger.post_journal(
            organization_id=organization_id,
            journal_type=JournalType.DEPOSIT,
            currency=money.currency,
            description=f"Deposit {tx.reference}",
            lines=[
                JournalLine(
                    ledger_account_id=cash_ledger.id,
                    direction=EntryDirection.DEBIT,
                    amount=money.amount,
                    currency=money.currency,
                    description="Cash in (simulated)",
                ),
                JournalLine(
                    ledger_account_id=account_ledger.id,
                    direction=EntryDirection.CREDIT,
                    amount=money.amount,
                    currency=money.currency,
                    description=f"Deposit to {account.account_number}",
                ),
            ],
            reference_type="transaction",
            reference_id=tx.id,
            correlation_id=tx.correlation_id,
            posted_by=created_by,
            metadata={"external_reference": external_reference},
        )
        tx.journal_id = result.journal.id
        self.balances.apply(
            account,
            ledger_delta=money.amount,
            change_type="DEPOSIT",
            reference_type="transaction",
            reference_id=tx.id,
            journal_id=result.journal.id,
            description=description,
        )
        self.transition(
            tx,
            TransactionStatus.COMPLETED,
            event_type="transaction.completed",
            payload={"journal_id": str(result.journal.id)},
        )
        metrics.transactions_total.labels(type=tx.transaction_type, status=tx.status).inc()
        enqueue_event(
            self.session,
            event_type=EventType.TRANSACTION_COMPLETED,
            aggregate_type="transaction",
            aggregate_id=tx.id,
            organization_id=organization_id,
            payload={
                "transaction_id": tx.id,
                "reference": tx.reference,
                "amount": tx.amount,
                "currency": tx.currency,
                "destination_account_id": account.id,
            },
            settings=self.settings,
        )
        return TransferResult(transaction=tx, journal=result.journal)

    # -------------------------------------------------------------- withdrawal
    def create_withdrawal(
        self,
        *,
        organization_id: uuid.UUID,
        account_id: uuid.UUID,
        amount: Decimal,
        currency: str,
        description: str | None = None,
        created_by: uuid.UUID | None = None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
    ) -> TransferResult:
        """Simulated outbound cash-out: customer account â†’ cash/clearing."""
        account = self.get_account(account_id, organization_id)
        money = Money(quantize(amount, currency), currency)
        if not money.is_positive():
            raise ValidationError("withdrawal amount must be positive", code="amount_not_positive")
        if account.currency != money.currency:
            raise ValidationError(
                "withdrawal currency must match the account currency", code="currency_mismatch"
            )
        self._assert_operable(account, "source", debit=True)

        cash_ledger = self._system_ledger_account(organization_id, "1030", money.currency)
        account_ledger = self._ledger_account_for(account)

        tx = self.build_transaction(
            organization_id=organization_id,
            transaction_type=TransactionType.WITHDRAWAL,
            amount=money,
            source_account_id=account.id,
            destination_account_id=None,
            description=description or "Simulated withdrawal",
            created_by=created_by,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
        self.transition(tx, TransactionStatus.PROCESSING, event_type="transaction.processing")

        result = self.ledger.post_journal(
            organization_id=organization_id,
            journal_type=JournalType.WITHDRAWAL,
            currency=money.currency,
            description=f"Withdrawal {tx.reference}",
            lines=[
                JournalLine(
                    ledger_account_id=account_ledger.id,
                    direction=EntryDirection.DEBIT,
                    amount=money.amount,
                    currency=money.currency,
                    description=f"Withdrawal from {account.account_number}",
                ),
                JournalLine(
                    ledger_account_id=cash_ledger.id,
                    direction=EntryDirection.CREDIT,
                    amount=money.amount,
                    currency=money.currency,
                    description="Cash out (simulated)",
                ),
            ],
            reference_type="transaction",
            reference_id=tx.id,
            correlation_id=tx.correlation_id,
            posted_by=created_by,
        )
        tx.journal_id = result.journal.id
        self.balances.apply(
            account,
            ledger_delta=-money.amount,
            change_type="WITHDRAWAL",
            reference_type="transaction",
            reference_id=tx.id,
            journal_id=result.journal.id,
            description=description,
        )
        self.transition(
            tx,
            TransactionStatus.COMPLETED,
            event_type="transaction.completed",
            payload={"journal_id": str(result.journal.id)},
        )
        metrics.transactions_total.labels(type=tx.transaction_type, status=tx.status).inc()
        enqueue_event(
            self.session,
            event_type=EventType.TRANSACTION_COMPLETED,
            aggregate_type="transaction",
            aggregate_id=tx.id,
            organization_id=organization_id,
            payload={
                "transaction_id": tx.id,
                "reference": tx.reference,
                "amount": tx.amount,
                "currency": tx.currency,
                "source_account_id": account.id,
            },
            settings=self.settings,
        )
        return TransferResult(transaction=tx, journal=result.journal)

    # ----------------------------------------------------------------- system
    def _system_ledger_account(
        self, organization_id: uuid.UUID, code: str, currency: str
    ) -> LedgerAccount:
        account = self.ledger.get_account_by_code(organization_id, code, currency)
        if account is None:
            raise NotFoundError(
                f"system ledger account {code}/{currency} is missing; run the chart bootstrap"
            )
        return account

    # ---------------------------------------------------------------- queries
    def list_transactions(
        self,
        *,
        organization_id: uuid.UUID,
        account_id: uuid.UUID | None = None,
        status: str | None = None,
        transaction_type: str | None = None,
        currency: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[Transaction], int]:
        from sqlalchemy import func, or_

        conditions = [Transaction.organization_id == organization_id]
        if account_id is not None:
            conditions.append(
                or_(
                    Transaction.source_account_id == account_id,
                    Transaction.destination_account_id == account_id,
                )
            )
        if status:
            conditions.append(Transaction.status == status)
        if transaction_type:
            conditions.append(Transaction.transaction_type == transaction_type)
        if currency:
            conditions.append(Transaction.currency == currency)
        if date_from:
            conditions.append(Transaction.created_at >= date_from)
        if date_to:
            conditions.append(Transaction.created_at <= date_to)

        total = self.session.execute(
            select(func.count(Transaction.id)).where(*conditions)
        ).scalar_one()
        rows = list(
            self.session.execute(
                select(Transaction)
                .where(*conditions)
                .order_by(Transaction.created_at.desc(), Transaction.id.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        return rows, int(total)

    def fail_pending(
        self,
        tx: Transaction,
        *,
        code: str,
        reason: str,
        actor_id: uuid.UUID | None = None,
    ) -> Transaction:
        """Mark a non-settled transaction as failed (compensating, not deleting)."""
        tx.failure_code = code
        tx.failure_reason = reason
        if tx.status in (TransactionStatus.PENDING.value, TransactionStatus.PROCESSING.value):
            self.transition(
                tx,
                TransactionStatus.FAILED,
                event_type="transaction.failed",
                reason=reason,
                actor_id=actor_id,
            )
            metrics.transactions_total.labels(type=tx.transaction_type, status=tx.status).inc()
            enqueue_event(
                self.session,
                event_type=EventType.TRANSACTION_FAILED,
                aggregate_type="transaction",
                aggregate_id=tx.id,
                organization_id=tx.organization_id,
                payload={"transaction_id": tx.id, "reason": reason, "code": code},
                settings=self.settings,
            )
            return tx
        if tx.status in (TransactionStatus.COMPLETED.value, TransactionStatus.PARTIALLY_REVERSED.value):
            raise ConflictError(
                "a settled transaction cannot be failed; issue a reversal instead",
                code="settled_transaction_cannot_fail",
            )
        return tx

