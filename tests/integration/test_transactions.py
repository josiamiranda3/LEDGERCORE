"""Integration tests for the transaction engine and balance management."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from ledgercore.modules.transactions.models import (
    ALLOWED_TRANSITIONS,
    TransactionStatus,
)
from ledgercore.shared.exceptions import (
    ConflictError,
    NotFoundError,
    ValidationError,
)

pytestmark = pytest.mark.integration


class TestTransfer:
    def test_valid_transfer_moves_money(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        result = service.create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("1000.00"),
            currency="BRL",
        )
        session.commit()
        assert result.transaction.status == "COMPLETED"
        assert result.journal.total_debit == Decimal("1000.00")
        assert result.journal.total_credit == Decimal("1000.00")

        balances = service.balances
        alice_balance = balances.summary(tenant["alice"])
        bob_balance = balances.summary(tenant["bob"])
        assert alice_balance.ledger_balance == Decimal("9000.00")
        assert bob_balance.ledger_balance == Decimal("6000.00")

    def test_insufficient_funds_rejected(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        with pytest.raises(Exception):
            service.create_transfer(
                organization_id=tenant["organization_id"],
                source_account_id=tenant["alice"].id,
                destination_account_id=tenant["bob"].id,
                amount=Decimal("999999.00"),
                currency="BRL",
            )
            session.flush()

    def test_same_account_rejected(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        with pytest.raises(ValidationError, match="must differ"):
            service.create_transfer(
                organization_id=tenant["organization_id"],
                source_account_id=tenant["alice"].id,
                destination_account_id=tenant["alice"].id,
                amount=Decimal("10.00"),
                currency="BRL",
            )

    def test_zero_amount_rejected(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        with pytest.raises(ValidationError):
            service.create_transfer(
                organization_id=tenant["organization_id"],
                source_account_id=tenant["alice"].id,
                destination_account_id=tenant["bob"].id,
                amount=Decimal("0.00"),
                currency="BRL",
            )

    def test_currency_mismatch_rejected(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        with pytest.raises(ValidationError, match="denominated in"):
            service.create_transfer(
                organization_id=tenant["organization_id"],
                source_account_id=tenant["alice"].id,
                destination_account_id=tenant["bob"].id,
                amount=Decimal("10.00"),
                currency="USD",
            )

    def test_blocked_account_cannot_send(self, tenant, session) -> None:
        from ledgercore.modules.accounts.models import AccountStatus
        from ledgercore.modules.accounts.service import AccountService
        from ledgercore.modules.transactions.service import TransactionService

        accounts = AccountService(session)
        accounts.change_status(
            account_id=tenant["alice"].id,
            organization_id=tenant["organization_id"],
            status=AccountStatus.BLOCKED,
            reason="fraud investigation",
        )
        session.flush()
        service = TransactionService(session)
        with pytest.raises(ValidationError, match="blocked"):
            service.create_transfer(
                organization_id=tenant["organization_id"],
                source_account_id=tenant["alice"].id,
                destination_account_id=tenant["bob"].id,
                amount=Decimal("10.00"),
                currency="BRL",
            )

    def test_closed_account_cannot_receive(self, tenant, session) -> None:
        from ledgercore.modules.accounts.models import AccountStatus
        from ledgercore.modules.accounts.service import AccountService
        from ledgercore.modules.transactions.service import TransactionService

        accounts = AccountService(session)
        # Closing requires a zero balance, so drain the account first: this is
        # exactly the operational rule (no account closes holding money).
        TransactionService(session).create_withdrawal(
            organization_id=tenant["organization_id"],
            account_id=tenant["bob"].id,
            amount=Decimal("5000.00"),
            currency="BRL",
        )
        session.flush()
        accounts.change_status(
            account_id=tenant["bob"].id,
            organization_id=tenant["organization_id"],
            status=AccountStatus.CLOSED,
            reason="customer request",
        )
        session.flush()
        service = TransactionService(session)
        with pytest.raises(ValidationError, match="closed"):
            service.create_transfer(
                organization_id=tenant["organization_id"],
                source_account_id=tenant["alice"].id,
                destination_account_id=tenant["bob"].id,
                amount=Decimal("10.00"),
                currency="BRL",
            )

    def test_account_with_balance_cannot_be_closed(self, tenant, session) -> None:
        from ledgercore.modules.accounts.models import AccountStatus
        from ledgercore.modules.accounts.service import AccountService

        with pytest.raises(ConflictError, match="non-zero balance"):
            AccountService(session).change_status(
                account_id=tenant["alice"].id,
                organization_id=tenant["organization_id"],
                status=AccountStatus.CLOSED,
                reason="attempt",
            )

    def test_cross_tenant_account_is_invisible(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        with pytest.raises(NotFoundError):
            service.get_account(uuid.uuid4(), tenant["organization_id"])


class TestStateMachine:
    def test_allowed_transitions_table(self) -> None:
        assert "PROCESSING" in ALLOWED_TRANSITIONS["PENDING"]
        assert "COMPLETED" in ALLOWED_TRANSITIONS["PROCESSING"]
        assert ALLOWED_TRANSITIONS["REVERSED"] == frozenset()

    def test_completed_cannot_return_to_pending(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        result = service.create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("100.00"),
            currency="BRL",
        )
        session.flush()
        from ledgercore.shared.exceptions import InvalidStateTransitionError

        with pytest.raises(InvalidStateTransitionError):
            service.transition(
                result.transaction,
                TransactionStatus.PENDING,
                event_type="illegal",
            )

    def test_events_are_appended_in_order(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        result = service.create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("50.00"),
            currency="BRL",
        )
        session.flush()
        sequences = [e.sequence for e in result.transaction.events]
        assert sequences == sorted(sequences)
        types = [e.event_type for e in result.transaction.events]
        assert "transaction.created" in types
        assert "transaction.completed" in types


class TestDepositWithdrawal:
    def test_deposit_credits_account(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        result = service.create_deposit(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("250.00"),
            currency="BRL",
        )
        session.commit()
        assert result.transaction.status == "COMPLETED"
        assert service.balances.summary(tenant["alice"]).ledger_balance == Decimal("10250.00")

    def test_withdrawal_debits_account(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        result = service.create_withdrawal(
            organization_id=tenant["organization_id"],
            account_id=tenant["alice"].id,
            amount=Decimal("300.00"),
            currency="BRL",
        )
        session.commit()
        assert result.transaction.status == "COMPLETED"
        assert service.balances.summary(tenant["alice"]).ledger_balance == Decimal("9700.00")

    def test_withdrawal_beyond_balance_rejected(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        with pytest.raises(Exception):
            service.create_withdrawal(
                organization_id=tenant["organization_id"],
                account_id=tenant["alice"].id,
                amount=Decimal("50000.00"),
                currency="BRL",
            )
            session.flush()

    def test_deposit_currency_must_match(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        with pytest.raises(ValidationError, match="currency"):
            service.create_deposit(
                organization_id=tenant["organization_id"],
                account_id=tenant["alice"].id,
                amount=Decimal("100.00"),
                currency="USD",
            )


class TestLedgerConsistency:
    def test_every_journal_is_balanced_after_operations(self, tenant, session) -> None:
        from sqlalchemy import select

        from ledgercore.modules.ledger.models import Journal
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        for amount in ("10.00", "20.50", "0.01", "999.99"):
            service.create_transfer(
                organization_id=tenant["organization_id"],
                source_account_id=tenant["alice"].id,
                destination_account_id=tenant["bob"].id,
                amount=Decimal(amount),
                currency="BRL",
            )
        session.flush()
        journals = session.execute(select(Journal)).scalars().all()
        assert journals
        for journal in journals:
            assert journal.total_debit == journal.total_credit
            assert journal.functional_total_debit == journal.functional_total_credit

    def test_pending_transaction_does_not_move_money(self, tenant, session) -> None:
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        before = service.balances.summary(tenant["alice"]).ledger_balance
        result = service.create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("100.00"),
            currency="BRL",
            execute_now=False,
        )
        session.flush()
        after = service.balances.summary(tenant["alice"]).ledger_balance
        assert result.transaction.status == "PENDING"
        assert before == after


class TestReversals:
    def test_full_reversal_restores_balances(self, tenant, session) -> None:
        from ledgercore.modules.reversals.service import ReversalService
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        result = service.create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("400.00"),
            currency="BRL",
        )
        session.commit()
        balance_after_transfer = service.balances.summary(tenant["alice"]).ledger_balance
        assert balance_after_transfer == Decimal("9600.00")

        reversal = ReversalService(session).reverse_transaction(
            organization_id=tenant["organization_id"],
            transaction_id=result.transaction.id,
            reason="customer request",
        )
        session.commit()
        assert reversal.is_full is True
        assert reversal.original.status == "REVERSED"
        assert service.balances.summary(tenant["alice"]).ledger_balance == Decimal("10000.00")

    def test_partial_reversal_accumulates(self, tenant, session) -> None:
        from ledgercore.modules.reversals.service import ReversalService
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        result = service.create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("1000.00"),
            currency="BRL",
        )
        session.commit()
        reversals = ReversalService(session)
        first = reversals.reverse_transaction(
            organization_id=tenant["organization_id"],
            transaction_id=result.transaction.id,
            amount=Decimal("300.00"),
            reason="partial 1",
        )
        session.commit()
        assert first.is_full is False
        assert first.original.status == "PARTIALLY_REVERSED"
        assert first.original.reversed_amount == Decimal("300.00")

        second = reversals.reverse_transaction(
            organization_id=tenant["organization_id"],
            transaction_id=result.transaction.id,
            amount=Decimal("700.00"),
            reason="partial 2",
        )
        session.commit()
        assert second.is_full is True
        assert second.original.status == "REVERSED"

    def test_over_reversal_rejected(self, tenant, session) -> None:
        from ledgercore.modules.reversals.service import ReversalService
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        result = service.create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("100.00"),
            currency="BRL",
        )
        session.commit()
        with pytest.raises(ValidationError, match="exceeds"):
            ReversalService(session).reverse_transaction(
                organization_id=tenant["organization_id"],
                transaction_id=result.transaction.id,
                amount=Decimal("200.00"),
                reason="too much",
            )

    def test_duplicate_full_reversal_rejected(self, tenant, session) -> None:
        from ledgercore.modules.reversals.service import ReversalService
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        result = service.create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("100.00"),
            currency="BRL",
        )
        session.commit()
        reversals = ReversalService(session)
        reversals.reverse_transaction(
            organization_id=tenant["organization_id"],
            transaction_id=result.transaction.id,
            reason="first",
        )
        session.commit()
        with pytest.raises(ConflictError):
            reversals.reverse_transaction(
                organization_id=tenant["organization_id"],
                transaction_id=result.transaction.id,
                reason="second",
            )

    def test_reversal_of_reversal_rejected(self, tenant, session) -> None:
        from ledgercore.modules.reversals.service import ReversalService
        from ledgercore.modules.transactions.service import TransactionService

        service = TransactionService(session)
        result = service.create_transfer(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            destination_account_id=tenant["bob"].id,
            amount=Decimal("100.00"),
            currency="BRL",
        )
        session.commit()
        reversals = ReversalService(session)
        reversal = reversals.reverse_transaction(
            organization_id=tenant["organization_id"],
            transaction_id=result.transaction.id,
            reason="first",
        )
        session.commit()
        with pytest.raises(ConflictError, match="reversal"):
            reversals.reverse_transaction(
                organization_id=tenant["organization_id"],
                transaction_id=reversal.reversal.id,
                reason="nested",
            )
