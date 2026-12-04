"""Verify database-level immutability and integrity guards.

Proves, against a real PostgreSQL database, that financial history cannot be
rewritten even by a direct SQL session that bypasses the application.

Run against a migrated database::

    python scripts/verify_db_guards.py
"""

from __future__ import annotations

import os
import sys
from decimal import Decimal

os.environ.setdefault(
    "LEDGERCORE_DATABASE_URL",
    "postgresql+psycopg://ledgercore:ledgercore_dev@127.0.0.1:55432/ledgercore_migrate",
)
os.environ.setdefault("LEDGERCORE_LOG_LEVEL", "ERROR")

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from ledgercore.bootstrap import bootstrap_demo_tenant, bootstrap_reference_data
from ledgercore.config import get_settings
from ledgercore.shared.database import build_engine, configure_database, get_session_factory

RESULTS: list[tuple[str, bool, str]] = []


def expect_blocked(label: str, statement: str, params: dict | None = None) -> None:
    """Assert that PostgreSQL refuses the statement."""
    engine = build_engine(get_settings())
    try:
        with engine.begin() as conn:
            conn.execute(text(statement), params or {})
        RESULTS.append((label, False, "statement unexpectedly succeeded"))
        print(f"  [FAIL] {label}: statement unexpectedly succeeded")
    except (DBAPIError, IntegrityError) as exc:
        message = str(exc).split("\n")[0][:140]
        RESULTS.append((label, True, message))
        print(f"  [PASS] {label}: blocked ({message})")
    except Exception as exc:
        RESULTS.append((label, False, f"unexpected {type(exc).__name__}: {exc}"))
        print(f"  [FAIL] {label}: unexpected {type(exc).__name__}")
    finally:
        engine.dispose()


def main() -> int:
    settings = get_settings()
    engine = build_engine(settings)
    configure_database(engine)


    # The schema is created by Alembic; this script only seeds data.
    with get_session_factory()() as session:
        from sqlalchemy import select

        from ledgercore.modules.organizations.models import Organization

        existing = session.execute(select(Organization)).scalars().first()
        if existing is None:
            bootstrap_reference_data(session, settings)
            bootstrap_demo_tenant(session, settings=settings)
            session.commit()
            print("seeded demo tenant")
        else:
            print(f"reusing tenant {existing.slug}")

    print("\n== immutability guards ==")
    # Guarantee at least one audit row exists so the UPDATE/DELETE guards are
    # actually exercised (an UPDATE matching zero rows proves nothing).
    engine = build_engine(settings)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO audit_logs
                    (id, organization_id, sequence, actor_type, action, resource_type,
                     outcome, occurred_at, entry_hash)
                SELECT gen_random_uuid(), o.id,
                       COALESCE((SELECT MAX(sequence) FROM audit_logs), 0) + 1,
                       'SYSTEM', 'guard.probe', 'audit_probe', 'SUCCESS', now(),
                       md5(random()::text)
                FROM organizations o LIMIT 1;
                """
            )
        )
    engine.dispose()

    expect_blocked(
        "journal_entries UPDATE is forbidden",
        "UPDATE journal_entries SET amount = 999 WHERE ctid = (SELECT ctid FROM journal_entries LIMIT 1);",
    )
    expect_blocked(
        "journal_entries DELETE is forbidden",
        "DELETE FROM journal_entries WHERE ctid = (SELECT ctid FROM journal_entries LIMIT 1);",
    )
    expect_blocked(
        "posted journal monetary fields are frozen",
        "UPDATE journals SET total_debit = total_debit + 1 WHERE status = 'POSTED' "
        "AND id = (SELECT id FROM journals WHERE status = 'POSTED' LIMIT 1);",
    )
    expect_blocked(
        "posted journal DELETE is forbidden",
        "DELETE FROM journals WHERE status = 'POSTED' "
        "AND id = (SELECT id FROM journals WHERE status = 'POSTED' LIMIT 1);",
    )
    expect_blocked(
        "audit_logs UPDATE is forbidden",
        "UPDATE audit_logs SET action = 'tampered' WHERE ctid = (SELECT ctid FROM audit_logs LIMIT 1);",
    )
    expect_blocked(
        "audit_logs DELETE is forbidden",
        "DELETE FROM audit_logs WHERE ctid = (SELECT ctid FROM audit_logs LIMIT 1);",
    )
    expect_blocked(
        "unbalanced journal rejected at commit",
        """
        INSERT INTO journal_entries
            (id, journal_id, line_number, ledger_account_id, organization_id,
             direction, amount, currency, functional_amount, functional_currency,
             exchange_rate, created_at)
        SELECT gen_random_uuid(),
               (SELECT id FROM journals WHERE status = 'POSTED' LIMIT 1),
               999999,
               (SELECT id FROM ledger_accounts LIMIT 1),
               (SELECT organization_id FROM journals WHERE status = 'POSTED' LIMIT 1),
               'DEBIT', 1.000000000000, 'BRL', 1.000000000000, 'BRL', 1, now();
        """,
    )

    print("\n== balance sanity ==")
    expect_blocked(
        "negative balance totals rejected",
        "UPDATE account_balances SET debit_total = -1 WHERE ctid = "
        "(SELECT ctid FROM account_balances LIMIT 1);",
    )

    print("\n== accounting equation (data check) ==")
    engine = build_engine(settings)
    with engine.connect() as conn:
        unbalanced = conn.execute(
            text(
                "SELECT count(*) FROM journals WHERE status = 'POSTED' "
                "AND total_debit <> total_credit;"
            )
        ).scalar_one()
        print(f"  unbalanced posted journals: {unbalanced}")
        RESULTS.append(("no unbalanced posted journals", unbalanced == 0, str(unbalanced)))

        total_debits, total_credits = conn.execute(
            text(
                "SELECT COALESCE(SUM(CASE WHEN direction='DEBIT' THEN amount END),0), "
                "       COALESCE(SUM(CASE WHEN direction='CREDIT' THEN amount END),0) "
                "FROM journal_entries;"
            )
        ).one()
        print(f"  sum(debits)={total_debits} sum(credits)={total_credits}")
        RESULTS.append(
            ("global debits == credits", Decimal(total_debits) == Decimal(total_credits), "ok")
        )
    engine.dispose()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n===== {passed}/{total} guard checks passed =====")
    if passed != total:
        for label, ok, detail in RESULTS:
            if not ok:
                print(f"  - {label}: {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
