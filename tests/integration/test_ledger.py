"""Integration tests for the double-entry ledger.

These run against a real PostgreSQL instance; the accounting guarantees cannot
be meaningfully tested against a mock.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from ledgercore.modules.ledger.models import EntryDirection, JournalType
from ledgercore.modules.ledger.service import JournalLine, LedgerService
from ledgercore.shared.exceptions import AccountingError, NotFoundError

pytestmark = pytest.mark.integration


@pytest.fixture()
def ledger(session, test_settings) -> LedgerService:
    return LedgerService(session, test_settings)


@pytest.fixture()
def chart(tenant, ledger) -> dict:
    return ledger.ensure_standard_chart(tenant["organization_id"], "BRL")


def _lines(account_a, account_b, amount: str, currency: str = "BRL") -> list[JournalLine]:
    return [
        JournalLine(
            ledger_account_id=account_a.id,
            direction=EntryDirection.DEBIT,
            amount=Decimal(amount),
            currency=currency,
        ),
        JournalLine(
            ledger_account_id=account_b.id,
            direction=EntryDirection.CREDIT,
            amount=Decimal(amount),
            currency=currency,
        ),
    ]


class TestChartOfAccounts:
    def test_standard_chart_is_created(self, chart: dict) -> None:
        assert len(chart) >= 15
        assert "1010" in chart  # settlement
        assert "2010" in chart  # customer deposits
        assert "4010" in chart  # fee revenue

    def test_chart_is_idempotent(self, tenant, ledger) -> None:
        first = ledger.ensure_standard_chart(tenant["organization_id"], "BRL")
        second = ledger.ensure_standard_chart(tenant["organization_id"], "BRL")
        assert {k: v.id for k, v in first.items()} == {k: v.id for k, v in second.items()}

    def test_parent_accounts_are_not_postable(self, chart: dict) -> None:
        assert chart["1000"].is_postable is False
        assert chart["2000"].is_postable is False
        assert chart["1010"].is_postable is True

    def test_customer_liability_accounts_have_credit_nature(self, chart: dict) -> None:
        assert chart["2010"].account_class == "LIABILITY"
        assert chart["2010"].nature == "CREDIT"

    def test_asset_accounts_have_debit_nature(self, chart: dict) -> None:
        assert chart["1010"].account_class == "ASSET"
        assert chart["1010"].nature == "DEBIT"


class TestJournalPosting:
    def test_posts_balanced_journal(self, tenant, ledger, chart) -> None:
        result = ledger.post_journal(
            organization_id=tenant["organization_id"],
            journal_type=JournalType.DEPOSIT,
            currency="BRL",
            description="test deposit",
            lines=_lines(chart["1030"], chart["2010"], "100.00"),
        )
        assert result.journal.total_debit == Decimal("100.00")
        assert result.journal.total_credit == Decimal("100.00")
        assert result.journal.status == "POSTED"
        assert len(result.entries) == 2
        tenant["transactions"].session.commit()

    def test_rejects_unbalanced_journal(self, tenant, ledger, chart) -> None:
        lines = [
            JournalLine(
                ledger_account_id=chart["1030"].id,
                direction=EntryDirection.DEBIT,
                amount=Decimal("100.00"),
                currency="BRL",
            ),
            JournalLine(
                ledger_account_id=chart["2010"].id,
                direction=EntryDirection.CREDIT,
                amount=Decimal("99.00"),
                currency="BRL",
            ),
        ]
        with pytest.raises(AccountingError, match="unbalanced"):
            ledger.post_journal(
                organization_id=tenant["organization_id"],
                journal_type=JournalType.ADJUSTMENT,
                currency="BRL",
                description="bad",
                lines=lines,
            )

    def test_rejects_single_line_journal(self, tenant, ledger, chart) -> None:
        with pytest.raises(Exception):
            ledger.post_journal(
                organization_id=tenant["organization_id"],
                journal_type=JournalType.ADJUSTMENT,
                currency="BRL",
                description="bad",
                lines=[
                    JournalLine(
                        ledger_account_id=chart["1030"].id,
                        direction=EntryDirection.DEBIT,
                        amount=Decimal("1.00"),
                        currency="BRL",
                    )
                ],
            )

    def test_rejects_zero_amount(self, tenant, ledger, chart) -> None:
        lines = [
            JournalLine(
                ledger_account_id=chart["1030"].id,
                direction=EntryDirection.DEBIT,
                amount=Decimal("0.00"),
                currency="BRL",
            ),
            JournalLine(
                ledger_account_id=chart["2010"].id,
                direction=EntryDirection.CREDIT,
                amount=Decimal("0.00"),
                currency="BRL",
            ),
        ]
        with pytest.raises(AccountingError):
            ledger.post_journal(
                organization_id=tenant["organization_id"],
                journal_type=JournalType.ADJUSTMENT,
                currency="BRL",
                description="zero",
                lines=lines,
            )

    def test_rejects_negative_amount(self, tenant, ledger, chart) -> None:
        lines = [
            JournalLine(
                ledger_account_id=chart["1030"].id,
                direction=EntryDirection.DEBIT,
                amount=Decimal("-10.00"),
                currency="BRL",
            ),
            JournalLine(
                ledger_account_id=chart["2010"].id,
                direction=EntryDirection.CREDIT,
                amount=Decimal("-10.00"),
                currency="BRL",
            ),
        ]
        with pytest.raises(AccountingError):
            ledger.post_journal(
                organization_id=tenant["organization_id"],
                journal_type=JournalType.ADJUSTMENT,
                currency="BRL",
                description="negative",
                lines=lines,
            )

    def test_rejects_mixed_currencies_in_one_journal(self, tenant, ledger, chart) -> None:
        lines = [
            JournalLine(
                ledger_account_id=chart["1030"].id,
                direction=EntryDirection.DEBIT,
                amount=Decimal("100.00"),
                currency="BRL",
            ),
            JournalLine(
                ledger_account_id=chart["2010"].id,
                direction=EntryDirection.CREDIT,
                amount=Decimal("100.00"),
                currency="USD",
            ),
        ]
        with pytest.raises(AccountingError, match="share one currency"):
            ledger.post_journal(
                organization_id=tenant["organization_id"],
                journal_type=JournalType.ADJUSTMENT,
                currency="BRL",
                description="mixed",
                lines=lines,
            )

    def test_rejects_non_postable_account(self, tenant, ledger, chart) -> None:
        with pytest.raises(AccountingError, match="not postable"):
            ledger.post_journal(
                organization_id=tenant["organization_id"],
                journal_type=JournalType.ADJUSTMENT,
                currency="BRL",
                description="parent",
                lines=_lines(chart["1000"], chart["2010"], "10.00"),
            )

    def test_journal_numbers_are_sequential(self, tenant, ledger, chart) -> None:
        numbers = []
        for _ in range(3):
            result = ledger.post_journal(
                organization_id=tenant["organization_id"],
                journal_type=JournalType.ADJUSTMENT,
                currency="BRL",
                description="seq",
                lines=_lines(chart["1030"], chart["2010"], "1.00"),
            )
            numbers.append(result.journal.journal_number)
        assert numbers == sorted(numbers)
        assert numbers[-1] - numbers[0] == 2


class TestImmutability:
    def test_posted_entries_cannot_be_updated(self, tenant, ledger, chart, session) -> None:
        from sqlalchemy import text

        result = ledger.post_journal(
            organization_id=tenant["organization_id"],
            journal_type=JournalType.ADJUSTMENT,
            currency="BRL",
            description="immutable",
            lines=_lines(chart["1030"], chart["2010"], "10.00"),
        )
        session.commit()
        entry_id = result.entries[0].id
        with pytest.raises(Exception):
            session.execute(
                text("UPDATE journal_entries SET amount = 999 WHERE id = :id"),
                {"id": entry_id},
            )
            session.flush()

    def test_posted_journal_cannot_be_deleted(self, tenant, ledger, chart, session) -> None:
        from sqlalchemy import text

        result = ledger.post_journal(
            organization_id=tenant["organization_id"],
            journal_type=JournalType.ADJUSTMENT,
            currency="BRL",
            description="nodelete",
            lines=_lines(chart["1030"], chart["2010"], "10.00"),
        )
        session.commit()
        with pytest.raises(Exception):
            session.execute(
                text("DELETE FROM journals WHERE id = :id"), {"id": result.journal.id}
            )
            session.flush()


class TestBalances:
    def test_balance_projection_tracks_postings(self, tenant, ledger, chart, session) -> None:
        from ledgercore.modules.ledger.models import AccountBalance

        ledger.post_journal(
            organization_id=tenant["organization_id"],
            journal_type=JournalType.DEPOSIT,
            currency="BRL",
            description="first",
            lines=_lines(chart["1030"], chart["2010"], "250.00"),
        )
        session.flush()
        balance = session.get(AccountBalance, chart["2010"].id)
        assert balance is not None
        assert balance.credit_total == Decimal("250.00")
        assert balance.natural_balance("CREDIT") == Decimal("250.00")

    def test_rebuild_from_entries_matches_projection(self, tenant, ledger, chart, session) -> None:
        ledger.post_journal(
            organization_id=tenant["organization_id"],
            journal_type=JournalType.DEPOSIT,
            currency="BRL",
            description="rebuild",
            lines=_lines(chart["1030"], chart["2010"], "321.45"),
        )
        session.flush()
        debit, credit, count = ledger.compute_balance_from_entries(chart["2010"].id)
        assert credit == Decimal("321.45")
        assert debit == Decimal("0")
        assert count == 1

    def test_insufficient_balance_rejected(self, tenant, ledger, chart, session) -> None:
        # 2010 is credit-normal; debiting it past zero would go negative.
        with pytest.raises(AccountingError, match="overdraw|insufficient"):
            ledger.post_journal(
                organization_id=tenant["organization_id"],
                journal_type=JournalType.WITHDRAWAL,
                currency="BRL",
                description="overdraw",
                lines=_lines(chart["2010"], chart["1030"], "50.00"),
            )
            session.flush()


class TestReversal:
    def test_full_reversal_mirrors_the_original(self, tenant, ledger, chart, session) -> None:
        original = ledger.post_journal(
            organization_id=tenant["organization_id"],
            journal_type=JournalType.DEPOSIT,
            currency="BRL",
            description="to reverse",
            lines=_lines(chart["1030"], chart["2010"], "100.00"),
        )
        session.flush()
        reversal = ledger.post_reversal(
            journal_id=original.journal.id,
            organization_id=tenant["organization_id"],
            description="reversal",
        )
        session.flush()
        assert reversal.journal.journal_type == "REVERSAL"
        assert reversal.journal.total_debit == original.journal.total_debit
        assert reversal.journal.reverses_journal_id == original.journal.id
        session.expire_all()
        refreshed = session.get(type(original.journal), original.journal.id)
        assert refreshed.status == "REVERSED"

    def test_double_reversal_rejected(self, tenant, ledger, chart, session) -> None:
        original = ledger.post_journal(
            organization_id=tenant["organization_id"],
            journal_type=JournalType.DEPOSIT,
            currency="BRL",
            description="double",
            lines=_lines(chart["1030"], chart["2010"], "100.00"),
        )
        session.flush()
        ledger.post_reversal(
            journal_id=original.journal.id,
            organization_id=tenant["organization_id"],
            description="first reversal",
        )
        session.flush()
        with pytest.raises(AccountingError, match="already reversed"):
            ledger.post_reversal(
                journal_id=original.journal.id,
                organization_id=tenant["organization_id"],
                description="second reversal",
            )

    def test_partial_reversal_caps_amounts(self, tenant, ledger, chart, session) -> None:
        original = ledger.post_journal(
            organization_id=tenant["organization_id"],
            journal_type=JournalType.DEPOSIT,
            currency="BRL",
            description="partial",
            lines=_lines(chart["1030"], chart["2010"], "100.00"),
        )
        session.flush()
        reversal = ledger.post_reversal(
            journal_id=original.journal.id,
            organization_id=tenant["organization_id"],
            description="partial reversal",
            max_amounts={chart["1030"].id: Decimal("40.00"), chart["2010"].id: Decimal("40.00")},
        )
        session.flush()
        assert reversal.journal.total_debit == Decimal("40.00")
        assert reversal.journal.total_debit == reversal.journal.total_credit


class TestTenantIsolation:
    def test_cross_tenant_posting_rejected(self, tenant, ledger, chart, session, test_settings) -> None:
        from ledgercore.modules.organizations.service import OrganizationService

        organizations = OrganizationService(session, test_settings)
        other = organizations.create(slug=f"other-{uuid.uuid4().hex[:8]}", legal_name="Other")
        session.flush()
        with pytest.raises(AccountingError, match="cross-organization"):
            ledger.post_journal(
                organization_id=other.id,
                journal_type=JournalType.ADJUSTMENT,
                currency="BRL",
                description="cross tenant",
                lines=_lines(chart["1030"], chart["2010"], "10.00"),
            )

    def test_unknown_account_raises(self, tenant, ledger) -> None:
        with pytest.raises(NotFoundError):
            ledger.get_account(uuid.uuid4())
