"""Administration service: health, operational counters and maintenance."""

from __future__ import annotations

import time
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import Account, AccountStatus
from ledgercore.modules.balances.models import CustomerBalance
from ledgercore.modules.idempotency.service import IdempotencyEngine
from ledgercore.modules.ledger.models import AccountBalance, Journal, LedgerAccount
from ledgercore.modules.reconciliation.models import ReconciliationItem, ReconciliationRun
from ledgercore.modules.reservations.models import Reservation, ReservationStatus
from ledgercore.modules.transactions.models import Transaction, TransactionStatus
from ledgercore.shared.database import check_database
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.models import OutboxEvent
from ledgercore.shared.events.outbox import OutboxPublisher
from ledgercore.shared.observability.metrics import metrics

_PROCESS_START = time.time()


class AdministrationService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ----------------------------------------------------------------- health
    def database_health(self) -> tuple[bool, str]:
        bind = self.session.get_bind()
        return check_database(bind if isinstance(bind, Engine) else None)

    def redis_health(self) -> tuple[bool, str]:
        if not self.settings.redis_enabled:
            return True, "disabled"
        try:
            import redis

            client = redis.Redis.from_url(
                self.settings.redis_url,
                socket_timeout=self.settings.redis_socket_timeout_seconds,
                socket_connect_timeout=self.settings.redis_socket_timeout_seconds,
            )
            client.ping()
            return True, "ok"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def health(self) -> dict[str, Any]:
        db_ok, db_detail = self.database_health()
        redis_ok, redis_detail = self.redis_health()
        backlog = 0
        if db_ok:
            backlog = int(
                self.session.execute(
                    select(func.count(OutboxEvent.id)).where(
                        OutboxEvent.status.in_(("PENDING", "FAILED"))
                    )
                ).scalar_one()
                or 0
            )
        metrics.db_healthy.set(1 if db_ok else 0)
        metrics.redis_healthy.set(1 if redis_ok else 0)
        return {
            "status": "ok" if db_ok else "degraded",
            "version": _version(),
            "environment": self.settings.environment,
            "database": "ok" if db_ok else db_detail,
            "redis": "ok" if redis_ok else redis_detail,
            "outbox_backlog": backlog,
            "uptime_seconds": round(time.time() - _PROCESS_START, 2),
        }

    def readiness(self) -> tuple[bool, dict[str, Any]]:
        """Readiness requires the database and a migrated schema."""
        db_ok, detail = self.database_health()
        if not db_ok:
            return False, {"ready": False, "reason": "database", "detail": detail}
        try:
            self.session.execute(select(func.count(LedgerAccount.id))).scalar_one()
        except Exception as exc:
            return False, {
                "ready": False,
                "reason": "schema_not_migrated",
                "detail": f"{type(exc).__name__}: {exc}",
            }
        return True, {"ready": True}

    # ------------------------------------------------------------- operations
    def operations(self, organization_id: uuid.UUID | None = None) -> dict[str, Any]:
        now = utcnow()
        outbox_publisher = OutboxPublisher(self.session, settings=self.settings)
        backlog, oldest_age = outbox_publisher.backlog()

        active_reservations = self.session.execute(
            select(func.count(Reservation.id)).where(
                Reservation.status == ReservationStatus.ACTIVE.value
            )
        ).scalar_one()
        expired_due = self.session.execute(
            select(func.count(Reservation.id)).where(
                Reservation.status == ReservationStatus.ACTIVE.value,
                Reservation.expires_at <= now,
            )
        ).scalar_one()

        pending_idempotency = self.session.execute(
            select(func.count()).select_from(
                __import__(
                    "ledgercore.modules.idempotency.models", fromlist=["IdempotencyRecord"]
                ).IdempotencyRecord
            ).where(
                __import__(
                    "ledgercore.modules.idempotency.models", fromlist=["IdempotencyRecord"]
                ).IdempotencyRecord.status
                == "IN_PROGRESS"
            )
        ).scalar_one()

        reconciliation_exceptions = self.session.execute(
            select(func.count(ReconciliationItem.id)).where(
                ReconciliationItem.status.in_(
                    ("MISMATCHED", "MISSING_INTERNAL", "MISSING_EXTERNAL", "DUPLICATE", "UNDER_REVIEW")
                )
            )
        ).scalar_one()

        pending_transactions = self.session.execute(
            select(func.count(Transaction.id)).where(
                Transaction.status.in_(
                    (TransactionStatus.PENDING.value, TransactionStatus.PROCESSING.value)
                )
            )
        ).scalar_one()

        open_reconciliation_runs = self.session.execute(
            select(func.count(ReconciliationRun.id)).where(
                ReconciliationRun.status.in_(("PENDING", "RUNNING"))
            )
        ).scalar_one()

        return {
            "generated_at": now,
            "outbox": {
                "backlog": backlog,
                "oldest_pending_age_seconds": round(oldest_age, 2),
                "dead_lettered": int(
                    self.session.execute(
                        select(func.count(OutboxEvent.id)).where(
                            OutboxEvent.status == "DEAD_LETTER"
                        )
                    ).scalar_one()
                    or 0
                ),
            },
            "workers": [
                {
                    "name": "outbox_publisher",
                    "status": "idle" if backlog == 0 else "pending_work",
                    "detail": f"{backlog} event(s) queued",
                },
                {
                    "name": "reservation_sweeper",
                    "status": "idle" if expired_due == 0 else "pending_work",
                    "detail": f"{expired_due} reservation(s) due to expire",
                },
            ],
            "reservations": {
                "active": int(active_reservations or 0),
                "due_to_expire": int(expired_due or 0),
            },
            "idempotency": {"in_progress": int(pending_idempotency or 0)},
            "reconciliation": {
                "open_exceptions": int(reconciliation_exceptions or 0),
                "open_runs": int(open_reconciliation_runs or 0),
            },
            "transactions": {"pending_or_processing": int(pending_transactions or 0)},
        }

    # ----------------------------------------------------------- integrity
    def ledger_integrity_report(
        self, organization_id: uuid.UUID | None = None, *, sample_limit: int = 500
    ) -> dict[str, Any]:
        """Verify the accounting equation and balance projections."""
        journal_conditions = []
        if organization_id is not None:
            journal_conditions.append(Journal.organization_id == organization_id)

        unbalanced = self.session.execute(
            select(func.count(Journal.id)).where(
                *journal_conditions,
                Journal.status == "POSTED",
                Journal.total_debit != Journal.total_credit,
            )
        ).scalar_one()

        functional_unbalanced = self.session.execute(
            select(func.count(Journal.id)).where(
                *journal_conditions,
                Journal.status == "POSTED",
                Journal.functional_total_debit != Journal.functional_total_credit,
            )
        ).scalar_one()

        # Every posted journal must have at least one debit and one credit.
        from ledgercore.modules.ledger.models import JournalEntry

        missing_sides = self.session.execute(
            select(func.count(Journal.id))
            .outerjoin(JournalEntry, JournalEntry.journal_id == Journal.id)
            .where(*journal_conditions, Journal.status == "POSTED")
            .group_by(Journal.id)
            .having(
                func.count(JournalEntry.id) < 2
            )
        ).all()

        drift_query = (
            select(func.count(AccountBalance.ledger_account_id))
            .join(LedgerAccount, LedgerAccount.id == AccountBalance.ledger_account_id)
            .where(
                (AccountBalance.debit_total < 0)
                | (AccountBalance.credit_total < 0)
                | (AccountBalance.entry_count < 0)
            )
        )
        if organization_id is not None:
            drift_query = drift_query.where(AccountBalance.organization_id == organization_id)
        invalid_balances = self.session.execute(drift_query).scalar_one()

        return {
            "checked_at": utcnow(),
            "journals_unbalanced": int(unbalanced or 0),
            "journals_unbalanced_functional": int(functional_unbalanced or 0),
            "journals_missing_sides": len(missing_sides),
            "invalid_balance_rows": int(invalid_balances or 0),
            "ok": (
                int(unbalanced or 0) == 0
                and int(functional_unbalanced or 0) == 0
                and len(missing_sides) == 0
                and int(invalid_balances or 0) == 0
            ),
        }

    def reconciliation_of_balances(
        self, organization_id: uuid.UUID, *, limit: int = 1000
    ) -> dict[str, Any]:
        """Compare customer balance projections with ledger-derived balances."""
        from ledgercore.modules.ledger.models import JournalEntry

        rows = self.session.execute(
            select(
                Account.id,
                Account.account_number,
                CustomerBalance.ledger_balance,
                Account.ledger_account_id,
            )
            .join(CustomerBalance, CustomerBalance.account_id == Account.id)
            .where(Account.organization_id == organization_id)
            .limit(limit)
        ).all()

        mismatches: list[dict[str, Any]] = []
        for account_id, account_number, projection, ledger_account_id in rows:
            if ledger_account_id is None:
                continue
            ledger = self.session.get(LedgerAccount, ledger_account_id)
            if ledger is None:
                continue
            debit, credit = self.session.execute(
                select(
                    func.coalesce(
                        func.sum(
                            case((JournalEntry.direction == "DEBIT", JournalEntry.amount), else_=0)
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case((JournalEntry.direction == "CREDIT", JournalEntry.amount), else_=0)
                        ),
                        0,
                    ),
                ).where(JournalEntry.ledger_account_id == ledger.id)
            ).one()
            derived = (
                Decimal(debit) - Decimal(credit)
                if ledger.nature == "DEBIT"
                else Decimal(credit) - Decimal(debit)
            )
            if derived != Decimal(projection):
                mismatches.append(
                    {
                        "account_id": str(account_id),
                        "account_number": account_number,
                        "projection": f"{Decimal(projection):f}",
                        "ledger": f"{derived:f}",
                        "drift": f"{Decimal(projection) - derived:f}",
                    }
                )
        return {
            "checked_accounts": len(rows),
            "mismatches": mismatches,
            "consistent": not mismatches,
            "checked_at": utcnow(),
        }

    # ---------------------------------------------------------- maintenance
    def purge_expired_idempotency(self, limit: int = 500) -> int:
        return IdempotencyEngine(self.session, self.settings).purge_expired(limit)

    def counts(self) -> dict[str, int]:
        return {
            "accounts": int(self.session.execute(select(func.count(Account.id))).scalar_one() or 0),
            "active_accounts": int(
                self.session.execute(
                    select(func.count(Account.id)).where(Account.status == AccountStatus.ACTIVE.value)
                ).scalar_one()
                or 0
            ),
            "transactions": int(
                self.session.execute(select(func.count(Transaction.id))).scalar_one() or 0
            ),
            "journals": int(self.session.execute(select(func.count(Journal.id))).scalar_one() or 0),
        }


def _version() -> str:
    from ledgercore import __version__

    return __version__


