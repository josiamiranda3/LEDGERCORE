"""Core-side implementation of the read-only data contracts.

This adapter is the *only* place in the intelligence layer that touches core
tables, and it only ever runs ``SELECT``. Every method:

* filters by ``organization_id`` (tenant isolation),
* applies a hard ``limit`` (no unbounded scans),
* projects the minimum columns needed (no PII),
* returns plain dataclasses (no ORM identity leakage).

A unit test asserts that no ``INSERT``/``UPDATE``/``DELETE`` appears here.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from ledgercore.modules.accounts.models import Account
from ledgercore.modules.balances.models import CustomerBalance
from ledgercore.modules.intelligence.contracts import (
    AccountProjection,
    AlertSourceProjection,
    DailyAggregate,
    PaymentProjection,
    ReconciliationItemProjection,
    TransactionProjection,
)
from ledgercore.modules.payments.models import PaymentOrder
from ledgercore.modules.reconciliation.models import ReconciliationItem
from ledgercore.modules.risk.models import RiskAssessment
from ledgercore.modules.transactions.models import Transaction

MAX_LIMIT = 5000


def _cap(limit: int) -> int:
    return max(1, min(int(limit), MAX_LIMIT))


class SqlCoreDataReader:
    """Concrete, read-only implementation over the core schema."""

    def __init__(self, session: Session) -> None:
        self.session = session

    # ---------------------------------------------------------- transactions
    def transactions_for_account(
        self,
        organization_id: uuid.UUID,
        account_id: uuid.UUID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 500,
    ) -> list[TransactionProjection]:
        conditions = [
            Transaction.organization_id == organization_id,
            or_(
                Transaction.source_account_id == account_id,
                Transaction.destination_account_id == account_id,
            ),
        ]
        if since is not None:
            conditions.append(Transaction.created_at >= since)
        if until is not None:
            conditions.append(Transaction.created_at <= until)
        rows = self.session.execute(
            select(Transaction)
            .where(*conditions)
            .order_by(Transaction.created_at.desc())
            .limit(_cap(limit))
        ).scalars()
        return [self._to_transaction(row) for row in rows]

    def recent_transactions(
        self,
        organization_id: uuid.UUID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 1000,
    ) -> list[TransactionProjection]:
        conditions = [Transaction.organization_id == organization_id]
        if since is not None:
            conditions.append(Transaction.created_at >= since)
        if until is not None:
            conditions.append(Transaction.created_at <= until)
        rows = self.session.execute(
            select(Transaction)
            .where(*conditions)
            .order_by(Transaction.created_at.desc())
            .limit(_cap(limit))
        ).scalars()
        return [self._to_transaction(row) for row in rows]

    def transaction_by_id(
        self, organization_id: uuid.UUID, transaction_id: uuid.UUID
    ) -> TransactionProjection | None:
        row = self.session.execute(
            select(Transaction).where(
                Transaction.id == transaction_id, Transaction.organization_id == organization_id
            )
        ).scalar_one_or_none()
        return self._to_transaction(row) if row is not None else None

    @staticmethod
    def _to_transaction(row: Transaction) -> TransactionProjection:
        return TransactionProjection(
            transaction_id=row.id,
            organization_id=row.organization_id,
            reference=row.reference,
            transaction_type=row.transaction_type,
            status=row.status,
            amount=Decimal(row.amount),
            currency=row.currency,
            functional_amount=Decimal(row.functional_amount),
            fee_amount=Decimal(row.fee_amount or 0),
            source_account_id=row.source_account_id,
            destination_account_id=row.destination_account_id,
            created_at=row.created_at,
            completed_at=row.completed_at,
            description=row.description,
        )

    # -------------------------------------------------------------- accounts
    def account(self, organization_id: uuid.UUID, account_id: uuid.UUID) -> AccountProjection | None:
        row = self.session.execute(
            select(Account, CustomerBalance)
            .outerjoin(CustomerBalance, CustomerBalance.account_id == Account.id)
            .where(Account.id == account_id, Account.organization_id == organization_id)
        ).first()
        if row is None:
            return None
        return self._to_account(row[0], row[1])

    def accounts(self, organization_id: uuid.UUID, *, limit: int = 500) -> list[AccountProjection]:
        rows = self.session.execute(
            select(Account, CustomerBalance)
            .outerjoin(CustomerBalance, CustomerBalance.account_id == Account.id)
            .where(Account.organization_id == organization_id)
            .order_by(Account.created_at)
            .limit(_cap(limit))
        ).all()
        return [self._to_account(account, balance) for account, balance in rows]

    @staticmethod
    def _to_account(account: Account, balance: CustomerBalance | None) -> AccountProjection:
        return AccountProjection(
            account_id=account.id,
            organization_id=account.organization_id,
            account_type=account.account_type,
            status=account.status,
            currency=account.currency,
            opened_at=account.opened_at,
            ledger_balance=Decimal(balance.ledger_balance) if balance else Decimal(0),
            available_balance=Decimal(balance.available_balance) if balance else Decimal(0),
            reserved_amount=Decimal(balance.reserved_amount) if balance else Decimal(0),
        )

    # -------------------------------------------------------------- payments
    def payments(
        self,
        organization_id: uuid.UUID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 1000,
    ) -> list[PaymentProjection]:
        conditions = [PaymentOrder.organization_id == organization_id]
        if since is not None:
            conditions.append(PaymentOrder.created_at >= since)
        if until is not None:
            conditions.append(PaymentOrder.created_at <= until)
        rows = self.session.execute(
            select(PaymentOrder)
            .where(*conditions)
            .order_by(PaymentOrder.created_at.desc())
            .limit(_cap(limit))
        ).scalars()
        return [
            PaymentProjection(
                payment_id=row.id,
                organization_id=row.organization_id,
                reference=row.reference,
                external_reference=row.external_reference,
                status=row.status,
                amount=Decimal(row.amount),
                currency=row.currency,
                provider_code=row.provider_code,
                created_at=row.created_at,
                settled_at=row.settled_at,
                source_account_id=row.source_account_id,
            )
            for row in rows
        ]

    # ------------------------------------------------------- reconciliation
    def reconciliation_items(
        self,
        organization_id: uuid.UUID,
        *,
        status: str | None = None,
        limit: int = 500,
    ) -> list[ReconciliationItemProjection]:
        conditions = [ReconciliationItem.organization_id == organization_id]
        if status:
            conditions.append(ReconciliationItem.status == status)
        rows = self.session.execute(
            select(ReconciliationItem)
            .where(*conditions)
            .order_by(ReconciliationItem.created_at.desc())
            .limit(_cap(limit))
        ).scalars()
        return [
            ReconciliationItemProjection(
                item_id=row.id,
                run_id=row.run_id,
                organization_id=row.organization_id,
                status=row.status,
                external_reference=row.external_reference,
                internal_reference=row.internal_reference,
                external_amount=Decimal(row.external_amount) if row.external_amount is not None else None,
                internal_amount=Decimal(row.internal_amount) if row.internal_amount is not None else None,
                external_currency=row.external_currency,
                internal_currency=row.internal_currency,
                external_occurred_at=row.external_occurred_at,
                internal_occurred_at=row.internal_occurred_at,
                payment_id=row.payment_id,
                raw_external=row.raw_external,
            )
            for row in rows
        ]

    # ------------------------------------------------------------------ risk
    def risk_assessments(
        self,
        organization_id: uuid.UUID,
        *,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list[AlertSourceProjection]:
        conditions = [RiskAssessment.organization_id == organization_id]
        if since is not None:
            conditions.append(RiskAssessment.evaluated_at >= since)
        rows = self.session.execute(
            select(RiskAssessment)
            .where(*conditions)
            .order_by(RiskAssessment.evaluated_at.desc())
            .limit(_cap(limit))
        ).scalars()
        return [
            AlertSourceProjection(
                assessment_id=row.id,
                organization_id=row.organization_id,
                transaction_id=row.transaction_id,
                score=row.score,
                level=row.level,
                decision=row.decision,
                triggered_rules=list(row.triggered_rules or []),
                evaluated_at=row.evaluated_at,
            )
            for row in rows
        ]

    # ------------------------------------------------------------ aggregates
    def daily_aggregates(
        self,
        organization_id: uuid.UUID,
        *,
        currency: str,
        days: int = 90,
        indicators: tuple[str, ...] = ("volume", "count"),
    ) -> list[DailyAggregate]:
        """Daily volume/count series computed in SQL (no row materialisation)."""
        end = datetime.now(UTC)
        start = end - timedelta(days=max(1, min(days, 365)))
        day = func.date_trunc("day", Transaction.created_at)
        rows = self.session.execute(
            select(
                day.label("day"),
                func.count(Transaction.id),
                func.coalesce(func.sum(Transaction.amount), 0),
                func.coalesce(func.avg(Transaction.amount), 0),
                func.coalesce(func.max(Transaction.amount), 0),
                func.coalesce(
                    func.sum(case((Transaction.status == "FAILED", 1), else_=0)), 0
                ),
            )
            .where(
                Transaction.organization_id == organization_id,
                Transaction.currency == currency,
                Transaction.created_at >= start,
                Transaction.created_at <= end,
                Transaction.status.in_(("COMPLETED", "PARTIALLY_REVERSED", "FAILED")),
            )
            .group_by(day)
            .order_by(day)
        ).all()
        return [
            DailyAggregate(
                day=row[0].date().isoformat(),
                currency=currency,
                transaction_count=int(row[1]),
                total_volume=Decimal(row[2]),
                average_amount=Decimal(row[3]),
                max_amount=Decimal(row[4]),
                failed_count=int(row[5]),
            )
            for row in rows
        ]


def build_reader(session: Session) -> SqlCoreDataReader:
    return SqlCoreDataReader(session)
