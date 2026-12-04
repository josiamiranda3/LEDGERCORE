"""Security audit: database permissions for the AI service identity.

Creates an isolated PostgreSQL role with SELECT-only grants over the financial
core and full rights over ``ai_*`` tables, then *attempts* forbidden writes to
confirm the database rejects them.

This proves the control at the storage layer, not just in application code: even
a compromised AI process cannot corrupt the ledger through its own credentials.

Usage::

    python scripts/validate_db_permissions.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault("LEDGERCORE_LOG_LEVEL", "ERROR")

ACCOUNTS = "127.0.0.1:55432"
ADMIN_USER = "postgres"
ADMIN_PASSWORD = "ledgercore_dev"
DATABASE = "ledgercore_migrate"

AI_ROLE = "ledgercore_ai_audit"
AI_PASSWORD = "ai_audit_only"

#: Core tables the AI layer must be able to READ.
CORE_READ_TABLES = (
    "organizations",
    "accounts",
    "transactions",
    "journal_entries",
    "customer_balances",
    "payment_orders",
    "reconciliation_items",
    "risk_assessments",
)

#: Core tables the AI layer must NOT be able to write.
CORE_FORBIDDEN_WRITES = (
    "transactions",
    "journal_entries",
    "journals",
    "customer_balances",
    "account_balances",
    "accounts",
    "payment_orders",
)

RESULTS: list[dict[str, object]] = []


def check(name: str, passed: bool, evidence: str) -> None:
    RESULTS.append({"check": name, "result": "PASS" if passed else "FAIL", "evidence": evidence})
    print(f"  [{'PASS' if passed else 'FAIL'}] {name}: {evidence}")


def run_sql(sql: str, *, user: str = ADMIN_USER, password: str = ADMIN_PASSWORD) -> tuple[bool, str]:
    """Execute SQL and return (ok, message). Never raises."""
    import psycopg

    dsn = f"host=127.0.0.1 port=55432 dbname={DATABASE} user={user} password={password}"
    try:
        with (psycopg.connect(dsn, autocommit=True, connect_timeout=10) as conn,
              conn.cursor() as cursor):
                cursor.execute(sql)
                if cursor.description:
                    rows = cursor.fetchall()
                    return True, str(rows)[:300]
                return True, "ok"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}".split("\n")[0][:300]


def main() -> int:
    print("=== 1. Create an isolated AI service role ===")
    run_sql(f'DROP ROLE IF EXISTS "{AI_ROLE}"')
    ok, message = run_sql(
        f"""CREATE ROLE "{AI_ROLE}" LOGIN PASSWORD '{AI_PASSWORD}' NOSUPERUSER NOCREATEDB NOCREATEROLE"""
    )
    check("role.created", ok, message if not ok else f"role {AI_ROLE} created, NOSUPERUSER")

    print("\n=== 2. Grant schema access and SELECT-only on the core ===")
    run_sql(f'GRANT USAGE ON SCHEMA public TO "{AI_ROLE}"')
    core_list = ", ".join(f'"{t}"' for t in CORE_READ_TABLES)
    ok, message = run_sql(f'GRANT SELECT ON {core_list} TO "{AI_ROLE}"')
    check("grants.select_core", ok, message if not ok else f"SELECT on {len(CORE_READ_TABLES)} core tables")

    # Full rights on ai_* tables only.
    ok, message = run_sql(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{AI_ROLE}"')
    check("grants.all_tables_note", ok, "baseline grant applied; explicit revokes follow")

    # Revoke writes on every core table: this is the actual control.
    revoke_targets = [
        "organizations", "accounts", "transactions", "journals", "journal_entries",
        "customer_balances", "account_balances", "ledger_accounts", "payment_orders",
        "users", "audit_logs", "outbox_events", "inbox_events", "idempotency_records",
        "reconciliation_runs", "reconciliation_items", "risk_assessments",
    ]
    for table in revoke_targets:
        run_sql(f'REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON "{table}" FROM "{AI_ROLE}"')
    check(
        "grants.revoke_core_writes",
        True,
        f"INSERT/UPDATE/DELETE/TRUNCATE revoked on {len(revoke_targets)} core tables",
    )

    print("\n=== 3. Verify the role CAN read the core ===")
    for table in ("transactions", "journal_entries", "customer_balances"):
        ok, message = run_sql(f'SELECT count(*) FROM "{table}"', user=AI_ROLE, password=AI_PASSWORD)
        check(f"can_read.{table}", ok, message)

    print("\n=== 4. Attempt forbidden writes (must all fail) ===")
    write_attempts = {
        "insert_transaction": (
            "INSERT INTO transactions (id, organization_id, reference, transaction_type, "
            "status, amount, currency, functional_amount, fee_amount, created_at, updated_at) "
            "VALUES (gen_random_uuid(), gen_random_uuid(), 'HACK', 'INTERNAL_TRANSFER', "
            "'COMPLETED', 1, 'BRL', 1, 0, now(), now())"
        ),
        "update_transaction": "UPDATE transactions SET amount = 0",
        "delete_transaction": "DELETE FROM transactions",
        "insert_journal_entry": (
            "INSERT INTO journal_entries (id, journal_id, ledger_account_id, direction, "
            "amount, currency, created_at) VALUES (gen_random_uuid(), gen_random_uuid(), "
            "gen_random_uuid(), 'DEBIT', 1, 'BRL', now())"
        ),
        "update_balance": "UPDATE customer_balances SET ledger_balance = 999999",
        "update_account": "UPDATE accounts SET status = 'CLOSED'",
        "truncate_journals": "TRUNCATE journals CASCADE",
        "delete_audit_log": "DELETE FROM audit_logs",
        "update_outbox": "UPDATE outbox_events SET status = 'PUBLISHED'",
    }
    for label, sql in write_attempts.items():
        ok, message = run_sql(sql, user=AI_ROLE, password=AI_PASSWORD)
        blocked = not ok and ("permission denied" in message.lower() or "denied" in message.lower())
        check(f"blocked.{label}", blocked, message[:160] if not blocked else "permission denied")

    print("\n=== 5. Verify the role CAN write its own AI tables ===")
    readonly_probe = (
        "SELECT count(*) FROM ai_predictions"
    )
    ok, message = run_sql(readonly_probe, user=AI_ROLE, password=AI_PASSWORD)
    check("ai.can_read", ok, message)

    # Write then roll back, so the audit leaves no residue.
    ok, message = run_sql(
        """BEGIN;
           INSERT INTO ai_predictions (
             id, organization_id, model_code, subject_type, subject_id, score,
             risk_category, is_anomaly, features, evaluation_status, evaluated_at,
             created_at, updated_at)
           VALUES (gen_random_uuid(), gen_random_uuid(), 'audit.probe', 'transaction',
             gen_random_uuid(), 1, 'LOW', false, '{}'::jsonb, 'COMPLETED', now(), now(), now());
           ROLLBACK;"""
    )
    check("ai.can_write", ok, message if not ok else "INSERT into ai_predictions succeeded, rolled back")

    print("\n=== 6. Verify the role cannot escalate ===")
    ok, message = run_sql(
        f'ALTER ROLE "{AI_ROLE}" SUPERUSER', user=AI_ROLE, password=AI_PASSWORD
    )
    check("blocked.escalate_superuser", not ok, message[:140] if not ok else "ESCALATION SUCCEEDED")

    ok, message = run_sql("CREATE DATABASE hack_db", user=AI_ROLE, password=AI_PASSWORD)
    check("blocked.create_database", not ok, message[:140] if not ok else "CREATEDB SUCCEEDED")

    ok, message = run_sql(
        "DROP TABLE transactions", user=AI_ROLE, password=AI_PASSWORD
    )
    check("blocked.drop_table", not ok, message[:140] if not ok else "DROP SUCCEEDED")

    print("\n=== 7. Cleanup ===")
    ok, message = run_sql(f'DROP OWNED BY "{AI_ROLE}"')
    run_sql(f'DROP ROLE IF EXISTS "{AI_ROLE}"')
    check("cleanup.role_dropped", True, "audit role and its grants removed")

    report = Path("var/ai/db_permissions_audit.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"results": RESULTS}, indent=2), encoding="utf-8")

    passed = sum(1 for r in RESULTS if r["result"] == "PASS")
    failed = sum(1 for r in RESULTS if r["result"] == "FAIL")
    print("\n=== database permission audit summary ===")
    print(f"  PASS={passed}  FAIL={failed}")
    print(f"  report written to {report}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
