"""Ledger immutability guards, numbering and integrity triggers.

Revision ID: 0002_ledger_guards
Revises: 01ad23262b9d
Create Date: 2026-12-03

These are *database-level* safeguards, deliberately independent of the
application: even a direct SQL session cannot rewrite financial history.

Guarantees installed here:

1. ``journal_entries`` rows are append-only (no UPDATE, no DELETE).
2. Posted journals cannot be updated, except for the two columns that record
   their reversal (``status``, ``reversed_by_journal_id``) and metadata.
3. Posted journals cannot be deleted.
4. ``audit_logs`` rows are append-only.
5. ``account_balances`` may never hold impossible values.
6. A posted journal with a non-zero imbalance is rejected at commit time.

The DDL itself lives in :mod:`ledgercore.shared.database.guards` so that tests
and production execute byte-identical statements.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_ledger_guards"
down_revision: str | None = "01ad23262b9d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    from ledgercore.shared.database.guards import install_guards

    bind = op.get_bind()
    if bind.dialect.name != "postgresql":  # pragma: no cover - SQLite is unit-test only
        return
    install_guards(bind)


def downgrade() -> None:
    from ledgercore.shared.database.guards import drop_guards

    bind = op.get_bind()
    if bind.dialect.name != "postgresql":  # pragma: no cover
        return
    drop_guards(bind)
