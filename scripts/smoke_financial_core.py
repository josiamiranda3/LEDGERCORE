"""End-to-end smoke run of the financial core against PostgreSQL.

This is a development aid, not a test: it exercises the real services on a
real database and prints the observed state so the numbers can be verified
by hand. Run with ``python scripts/smoke_financial_core.py``.
"""

from __future__ import annotations

import sys
import uuid
from decimal import Decimal

from sqlalchemy import select

from ledgercore.bootstrap import bootstrap_demo_tenant, bootstrap_reference_data
from ledgercore.config import get_settings
from ledgercore.models_registry import Base
from ledgercore.modules.accounts.models import Account
from ledgercore.modules.balances.models import CustomerBalance
from ledgercore.modules.ledger.models import Journal, JournalEntry
from ledgercore.modules.transactions.service import TransactionService
from ledgercore.shared.database import build_engine, configure_database
from ledgercore.shared.money import Money


def main() -> int:
    settings = get_settings()
    engine = build_engine(settings)
    configure_database(engine)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    from sqlalchemy.orm import Session

    with Session(engine, expire_on_commit=False) as session:
        bootstrap_reference_data(session, settings)
        demo = bootstrap_demo_tenant(session, settings=settings)
        session.commit()
        print("demo tenant:", demo["organization_slug"], demo["email"])
        print("accounts:", demo["accounts"])

        organization_id = uuid.UUID(str(demo["organization_id"]))
        alice_number = str(demo["accounts"]["alice"])  # type: ignore[index]
        bob_number = str(demo["accounts"]["bob"])  # type: ignore[index]

        alice = session.execute(
            select(Account).where(Account.account_number == alice_number)
        ).scalar_one()
        bob = session.execute(
            select(Account).where(Account.account_number == bob_number)
        ).scalar_one()

        balances = session.execute(select(CustomerBalance)).scalars().all()
        print("\n-- opening balances --")
        for row in balances:
            print(f"  {row.account_id}: ledger={row.ledger_balance} available={row.available_balance}")

        print("\n-- transfer 1.234,56 --")
        tx_service = TransactionService(session, settings)
        result = tx_service.create_transfer(
            organization_id=organization_id,
            source_account_id=alice.id,
            destination_account_id=bob.id,
            amount=Decimal("1234.56"),
            currency="BRL",
            description="smoke transfer",
        )
        session.commit()
        print("  tx:", result.transaction.reference, result.transaction.status)
        print("  journal:", result.journal.journal_number, result.journal.total_debit)

        print("\n-- ledger balance check --")
        journals = session.execute(select(Journal)).scalars().all()
        unbalanced = [j for j in journals if j.total_debit != j.total_credit]
        print(f"  journals={len(journals)} unbalanced={len(unbalanced)}")
        entries = session.execute(select(JournalEntry)).scalars().all()
        debits = sum((e.amount for e in entries if e.direction == "DEBIT"), Decimal(0))
        credits = sum((e.amount for e in entries if e.direction == "CREDIT"), Decimal(0))
        print(f"  sum(debits)={debits} sum(credits)={credits} equal={debits == credits}")

        print("\n-- balances after transfer --")
        session.expire_all()
        for row in session.execute(select(CustomerBalance)).scalars().all():
            print(f"  {row.account_id}: ledger={row.ledger_balance} available={row.available_balance}")

        print("\n-- reversal --")
        from ledgercore.modules.reversals.service import ReversalService

        reversal = ReversalService(session, settings).reverse_transaction(
            organization_id=organization_id,
            transaction_id=result.transaction.id,
            reason="smoke reversal",
        )
        session.commit()
        print(
            f"  reversed={reversal.reversed_amount} full={reversal.is_full} "
            f"original_status={reversal.original.status}"
        )

        session.expire_all()
        print("\n-- balances after reversal --")
        for row in session.execute(select(CustomerBalance)).scalars().all():
            print(f"  {row.account_id}: ledger={row.ledger_balance} available={row.available_balance}")

        money = Money(Decimal("100.00"), "BRL")
        print("\nDecimal sanity:", money, money.minor_units())
    print("\nSMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
