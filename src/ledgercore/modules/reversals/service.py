"""Transaction reversal: full and partial, always compensating and auditable.

A reversal never edits or deletes the original posting. It creates:

* a **new** ``REVERSAL`` transaction (business layer), and
* a compensating journal whose lines mirror the original (accounting layer).

Partial reversals cap the mirrored amount on *every* account of the original
journal, which keeps the compensating journal balanced by construction.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import Account
from ledgercore.modules.balances.service import BalanceService
from ledgercore.modules.ledger.models import Journal, JournalStatus
from ledgercore.modules.ledger.service import LedgerService
from ledgercore.modules.transactions.models import Transaction, TransactionStatus, TransactionType
from ledgercore.modules.transactions.service import TransactionService
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import ConflictError, ValidationError
from ledgercore.shared.money import Money, quantize


@dataclass(slots=True)
class ReversalResult:
    original: Transaction
    reversal: Transaction
    reversed_amount: Decimal
    is_full: bool


class ReversalService:
    """Creates reversal transactions backed by compensating journals."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.ledger = LedgerService(session, self.settings)
        self.transactions = TransactionService(session, self.settings)
        self.balances = BalanceService(session, self.settings)

    # ----------------------------------------------------------------- public
    def reverse_transaction(
        self,
        *,
        organization_id: uuid.UUID,
        transaction_id: uuid.UUID,
        amount: Decimal | None = None,
        reason: str,
        actor_id: uuid.UUID | None = None,
        correlation_id: str | None = None,
    ) -> ReversalResult:
        original = self.transactions.get_transaction(transaction_id, organization_id)

        if original.status not in (
            TransactionStatus.COMPLETED.value,
            TransactionStatus.PARTIALLY_REVERSED.value,
        ):
            raise ConflictError(
                f"transaction in status {original.status} cannot be reversed",
                code="transaction_not_reversible",
                details={"status": original.status},
            )
        if original.journal_id is None:
            raise ConflictError(
                "transaction has no posted journal to reverse", code="transaction_without_journal"
            )
        if original.transaction_type == TransactionType.REVERSAL.value:
            raise ConflictError("a reversal cannot itself be reversed", code="reversal_of_reversal")

        already_reversed = Decimal(original.reversed_amount or 0)
        remaining = Decimal(original.amount) - already_reversed
        if remaining <= 0:
            raise ConflictError(
                "transaction is already fully reversed", code="transaction_already_reversed"
            )

        requested = quantize(Decimal(amount), original.currency) if amount is not None else remaining
        if requested <= 0:
            raise ValidationError("reversal amount must be positive", code="amount_not_positive")
        if requested > remaining:
            raise ValidationError(
                "reversal amount exceeds the remaining reversible amount",
                code="reversal_amount_exceeds_remaining",
                details={"remaining": str(remaining), "requested": str(requested)},
            )

        is_full = requested == remaining
        reversal_tx, journal_id = self._create_reversal_transaction(
            original=original,
            amount=requested,
            is_full=is_full,
            reason=reason,
            actor_id=actor_id,
            correlation_id=correlation_id,
        )

        original.reversed_amount = already_reversed + requested
        original.reversal_count = (original.reversal_count or 0) + 1
        original.reversal_journal_id = journal_id
        fully_reversed = original.reversed_amount == Decimal(original.amount)
        self.transactions.transition(
            original,
            TransactionStatus.REVERSED if fully_reversed else TransactionStatus.PARTIALLY_REVERSED,
            event_type="transaction.reversed" if fully_reversed else "transaction.partially_reversed",
            reason=reason,
            actor_id=actor_id,
            payload={"reversal_transaction_id": str(reversal_tx.id), "amount": str(requested)},
        )

        enqueue_event(
            self.session,
            event_type=(
                EventType.TRANSACTION_REVERSED if fully_reversed else EventType.TRANSACTION_PARTIALLY_REVERSED
            ),
            aggregate_type="transaction",
            aggregate_id=original.id,
            organization_id=organization_id,
            payload={
                "transaction_id": original.id,
                "reversal_transaction_id": reversal_tx.id,
                "journal_id": journal_id,
                "amount": str(requested),
                "currency": original.currency,
                "is_full": fully_reversed,
            },
            settings=self.settings,
        )
        self.session.flush()
        return ReversalResult(
            original=original,
            reversal=reversal_tx,
            reversed_amount=requested,
            is_full=fully_reversed,
        )

    # ---------------------------------------------------------------- private
    def _create_reversal_transaction(
        self,
        *,
        original: Transaction,
        amount: Decimal,
        is_full: bool,
        reason: str,
        actor_id: uuid.UUID | None,
        correlation_id: str | None,
    ) -> tuple[Transaction, uuid.UUID]:
        money = Money(amount, original.currency)
        source_id, destination_id = original.source_account_id, original.destination_account_id

        if source_id is None and destination_id is None:  # pragma: no cover - guarded by model
            raise ConflictError("original transaction has no account", code="transaction_without_account")

        if source_id is None:
            # Deposit reversal: value flows from the customer back to cash.
            reversal_source, reversal_destination = destination_id, None
        elif destination_id is None:
            # Withdrawal reversal: value flows from cash back to the customer.
            reversal_source, reversal_destination = None, source_id
        else:
            reversal_source, reversal_destination = destination_id, source_id

        tx = self.transactions.build_transaction(
            organization_id=original.organization_id,
            transaction_type=TransactionType.REVERSAL,
            amount=money,
            source_account_id=reversal_source,
            destination_account_id=reversal_destination,
            description=f"Reversal of {original.reference}: {reason}",
            created_by=actor_id,
            correlation_id=correlation_id,
        )
        tx.original_transaction_id = original.id
        self.transactions.transition(
            tx,
            TransactionStatus.PROCESSING,
            event_type="transaction.processing",
            reason="reversal",
            actor_id=actor_id,
        )

        # A partial reversal caps every mirrored line at the requested amount.
        max_amounts: dict[uuid.UUID, Decimal] | None = None
        if not is_full:
            original_journal = self.session.get(Journal, original.journal_id)
            assert original_journal is not None
            max_amounts = {
                entry.ledger_account_id: money.amount for entry in original_journal.entries
            }

        assert original.journal_id is not None
        result = self.ledger.post_reversal(
            journal_id=original.journal_id,
            organization_id=original.organization_id,
            description=f"Reversal of {original.reference}: {reason}",
            url_reference_type="transaction",
            reference_id=tx.id,
            correlation_id=correlation_id,
            posted_by=actor_id,
            max_amounts=max_amounts,
            metadata={"original_transaction_id": str(original.id), "is_full": is_full},
        )
        tx.journal_id = result.journal.id

        if is_full:
            original_journal = self.session.get(Journal, original.journal_id)
            if original_journal is not None:
                original_journal.status = JournalStatus.REVERSED.value

        self._mirror_balance(
            original=original,
            tx=tx,
            journal_id=result.journal.id,
            money=money,
            reversal_source=reversal_source,
            reversal_destination=reversal_destination,
            reason=reason,
        )

        self.transactions.transition(
            tx,
            TransactionStatus.COMPLETED,
            event_type="transaction.completed",
            reason="reversal completed",
            actor_id=actor_id,
            payload={"journal_id": str(result.journal.id), "reverses_transaction_id": str(original.id)},
        )
        return tx, result.journal.id

    def _mirror_balance(
        self,
        *,
        original: Transaction,
        tx: Transaction,
        journal_id: uuid.UUID,
        money: Money,
        reversal_source: uuid.UUID | None,
        reversal_destination: uuid.UUID | None,
        reason: str,
    ) -> None:
        if reversal_source is not None and reversal_destination is not None:
            src = self.transactions.get_account(reversal_source, original.organization_id)
            dst = self.transactions.get_account(reversal_destination, original.organization_id)
            self.balances.apply(
                src,
                ledger_delta=-money.amount,
                change_type="REVERSAL_DEBIT",
                reference_type="transaction",
                reference_id=tx.id,
                journal_id=journal_id,
                description=reason,
            )
            self.balances.apply(
                dst,
                ledger_delta=money.amount,
                change_type="REVERSAL_CREDIT",
                reference_type="transaction",
                reference_id=tx.id,
                journal_id=journal_id,
                description=reason,
            )
            return

        customer_id = reversal_destination if reversal_destination is not None else reversal_source
        assert customer_id is not None
        account = self.transactions.get_account(customer_id, original.organization_id)
        delta = money.amount if reversal_destination is not None else -money.amount
        self.balances.apply(
            account,
            ledger_delta=delta,
            change_type="REVERSAL",
            reference_type="transaction",
            reference_id=tx.id,
            journal_id=journal_id,
            description=reason,
        )

    # ------------------------------------------------------------------ query
    def list_reversals(self, transaction_id: uuid.UUID, organization_id: uuid.UUID) -> list[Transaction]:
        original = self.transactions.get_transaction(transaction_id, organization_id)
        return list(
            self.session.execute(
                select(Transaction)
                .where(Transaction.original_transaction_id == original.id)
                .order_by(Transaction.created_at)
            ).scalars()
        )

    def reversible_accounts(self, transaction: Transaction) -> list[Account]:  # pragma: no cover
        found = []
        for account_id in (transaction.source_account_id, transaction.destination_account_id):
            if account_id is None:
                continue
            account = self.session.get(Account, account_id)
            if account is not None:
                found.append(account)
        return found

