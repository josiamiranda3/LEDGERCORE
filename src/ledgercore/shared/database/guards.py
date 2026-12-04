"""Database-level integrity guards.

These statements install the guarantees that must hold *regardless of the
application*: no code path, and no manual SQL session, may rewrite posted
financial history.

They live here (rather than inline in the migration) so that the migration and
the test-schema bootstrap execute exactly the same DDL — a single source of
truth prevents the tested schema from drifting away from the deployed one.
"""

from __future__ import annotations

#: Ordered DDL statements installing the triggers and helper functions.
GUARD_DDL: tuple[str, ...] = (
    # ---------------------------------------------------------- journal entries
    """
    CREATE OR REPLACE FUNCTION ledgercore_forbid_journal_entry_mutation()
    RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION
            'journal_entries are append-only: % is forbidden on a posted ledger',
            TG_OP
            USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql;
    """,
    """
    CREATE TRIGGER trg_journal_entries_no_update
    BEFORE UPDATE ON journal_entries
    FOR EACH ROW EXECUTE FUNCTION ledgercore_forbid_journal_entry_mutation();
    """,
    """
    CREATE TRIGGER trg_journal_entries_no_delete
    BEFORE DELETE ON journal_entries
    FOR EACH ROW EXECUTE FUNCTION ledgercore_forbid_journal_entry_mutation();
    """,
    # --------------------------------------------------------------- journals
    """
    CREATE OR REPLACE FUNCTION ledgercore_guard_journal_update()
    RETURNS trigger AS $$
    BEGIN
        IF OLD.status = 'POSTED' THEN
            IF NEW.total_debit      <> OLD.total_debit
            OR NEW.total_credit     <> OLD.total_credit
            OR NEW.currency         <> OLD.currency
            OR NEW.journal_type     <> OLD.journal_type
            OR NEW.journal_number   <> OLD.journal_number
            OR NEW.organization_id  <> OLD.organization_id
            OR NEW.posted_at        IS DISTINCT FROM OLD.posted_at
            OR NEW.description      <> OLD.description THEN
                RAISE EXCEPTION
                    'posted journal % is immutable', OLD.journal_number
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NEW.status NOT IN ('POSTED', 'REVERSED') THEN
                RAISE EXCEPTION
                    'posted journal % may only move to REVERSED', OLD.journal_number
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;
    """,
    """
    CREATE TRIGGER trg_journals_guard_update
    BEFORE UPDATE ON journals
    FOR EACH ROW EXECUTE FUNCTION ledgercore_guard_journal_update();
    """,
    """
    CREATE OR REPLACE FUNCTION ledgercore_guard_journal_delete()
    RETURNS trigger AS $$
    BEGIN
        IF OLD.status IN ('POSTED', 'REVERSED') THEN
            RAISE EXCEPTION
                'posted journal % cannot be deleted; post a reversal instead',
                OLD.journal_number
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN OLD;
    END;
    $$ LANGUAGE plpgsql;
    """,
    """
    CREATE TRIGGER trg_journals_guard_delete
    BEFORE DELETE ON journals
    FOR EACH ROW EXECUTE FUNCTION ledgercore_guard_journal_delete();
    """,
    # ------------------------------------------------------------------ audit
    """
    CREATE OR REPLACE FUNCTION ledgercore_forbid_audit_mutation()
    RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION
            'audit_logs are append-only: % is forbidden', TG_OP
            USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql;
    """,
    """
    CREATE TRIGGER trg_audit_logs_no_update
    BEFORE UPDATE ON audit_logs
    FOR EACH ROW EXECUTE FUNCTION ledgercore_forbid_audit_mutation();
    """,
    """
    CREATE TRIGGER trg_audit_logs_no_delete
    BEFORE DELETE ON audit_logs
    FOR EACH ROW EXECUTE FUNCTION ledgercore_forbid_audit_mutation();
    """,
    # --------------------------------------------------- balance sanity
    """
    CREATE OR REPLACE FUNCTION ledgercore_check_balance_non_negative()
    RETURNS trigger AS $$
    BEGIN
        IF NEW.debit_total < 0 OR NEW.credit_total < 0 THEN
            RAISE EXCEPTION
                'account_balances totals cannot be negative'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;
    """,
    """
    CREATE TRIGGER trg_account_balances_non_negative
    BEFORE INSERT OR UPDATE ON account_balances
    FOR EACH ROW EXECUTE FUNCTION ledgercore_check_balance_non_negative();
    """,
    # ------------------------------------------------- commit-time balance check
    """
    CREATE OR REPLACE FUNCTION ledgercore_verify_journal_balance()
    RETURNS trigger AS $$
    DECLARE
        debit_sum  NUMERIC;
        credit_sum NUMERIC;
        j_status   TEXT;
    BEGIN
        SELECT status INTO j_status FROM journals WHERE id = NEW.journal_id;
        IF j_status = 'POSTED' THEN
            SELECT
                COALESCE(SUM(CASE WHEN direction = 'DEBIT'  THEN amount ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN direction = 'CREDIT' THEN amount ELSE 0 END), 0)
              INTO debit_sum, credit_sum
              FROM journal_entries
             WHERE journal_id = NEW.journal_id;

            IF debit_sum <> credit_sum THEN
                RAISE EXCEPTION
                    'journal % is unbalanced at commit: debits % <> credits %',
                    NEW.journal_id, debit_sum, credit_sum
                    USING ERRCODE = 'check_violation';
            END IF;
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;
    """,
    """
    CREATE CONSTRAINT TRIGGER trg_journal_entries_balanced
    AFTER INSERT ON journal_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledgercore_verify_journal_balance();
    """,
    # ------------------------------------------------------------- indexes
    """
    CREATE INDEX IF NOT EXISTS ix_journal_entries_org_created
    ON journal_entries (organization_id, created_at DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_transactions_org_completed
    ON transactions (organization_id, completed_at DESC)
    WHERE status = 'COMPLETED';
    """,
)

#: Drop statements, in reverse dependency order.
GUARD_DROP_DDL: tuple[str, ...] = (
    "DROP INDEX IF EXISTS ix_transactions_org_completed;",
    "DROP INDEX IF EXISTS ix_journal_entries_org_created;",
    "DROP TRIGGER IF EXISTS trg_journal_entries_balanced ON journal_entries;",
    "DROP FUNCTION IF EXISTS ledgercore_verify_journal_balance();",
    "DROP TRIGGER IF EXISTS trg_account_balances_non_negative ON account_balances;",
    "DROP FUNCTION IF EXISTS ledgercore_check_balance_non_negative();",
    "DROP TRIGGER IF EXISTS trg_audit_logs_no_delete ON audit_logs;",
    "DROP TRIGGER IF EXISTS trg_audit_logs_no_update ON audit_logs;",
    "DROP FUNCTION IF EXISTS ledgercore_forbid_audit_mutation();",
    "DROP TRIGGER IF EXISTS trg_journals_guard_delete ON journals;",
    "DROP FUNCTION IF EXISTS ledgercore_guard_journal_delete();",
    "DROP TRIGGER IF EXISTS trg_journals_guard_update ON journals;",
    "DROP FUNCTION IF EXISTS ledgercore_guard_journal_update();",
    "DROP TRIGGER IF EXISTS trg_journal_entries_no_delete ON journal_entries;",
    "DROP TRIGGER IF EXISTS trg_journal_entries_no_update ON journal_entries;",
    "DROP FUNCTION IF EXISTS ledgercore_forbid_journal_entry_mutation();",
)


def install_guards(connection) -> None:
    """Install every guard on ``connection`` (idempotent)."""
    from sqlalchemy import text

    for statement in GUARD_DDL:
        connection.execute(text(statement))


def drop_guards(connection) -> None:
    from sqlalchemy import text

    for statement in GUARD_DROP_DDL:
        connection.execute(text(statement))
