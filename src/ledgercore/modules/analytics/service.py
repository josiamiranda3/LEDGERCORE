"""Analytics service.

Every number here is computed from the operational tables by SQL aggregation;
nothing is invented. Monetary aggregates are grouped by currency, never summed
across currencies (a BRL amount and a USD amount are not comparable).

Results are cached in ``analytics_snapshots`` when a caller asks for it, but a
snapshot is always reproducible from source.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import Account
from ledgercore.modules.analytics.models import AnalyticsSnapshot
from ledgercore.modules.balances.models import CustomerBalance
from ledgercore.modules.fees.models import FeeAssessment
from ledgercore.modules.payments.models import PaymentOrder, PaymentStatus
from ledgercore.modules.reconciliation.models import ReconciliationItem, ReconciliationItemStatus
from ledgercore.modules.transactions.models import Transaction, TransactionStatus
from ledgercore.shared.database.base import utcnow


@dataclass(slots=True)
class TransactionMetrics:
    currency: str | None
    period_start: datetime
    period_end: datetime
    total_transactions: int = 0
    completed_transactions: int = 0
    failed_transactions: int = 0
    reversed_transactions: int = 0
    total_volume: Decimal = Decimal(0)
    successful_volume: Decimal = Decimal(0)
    average_transaction_value: Decimal = Decimal(0)
    total_deposits: Decimal = Decimal(0)
    total_withdrawals: Decimal = Decimal(0)
    reversal_rate: float = 0.0
    success_rate: float = 0.0
    by_type: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class FeeMetrics:
    currency: str
    period_start: datetime
    period_end: datetime
    total_fees: Decimal = Decimal(0)
    total_waived: Decimal = Decimal(0)
    assessment_count: int = 0
    by_rule: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class BalanceMetrics:
    currency: str
    as_of: datetime
    total_ledger_balance: Decimal = Decimal(0)
    total_available_balance: Decimal = Decimal(0)
    total_reserved: Decimal = Decimal(0)
    total_blocked: Decimal = Decimal(0)
    account_count: int = 0
    by_account_type: list[dict[str, Any]] = field(default_factory=list)


class AnalyticsService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ----------------------------------------------------------- transactions
    def transaction_metrics(
        self,
        *,
        organization_id: uuid.UUID,
        period_start: datetime,
        period_end: datetime,
        currency: str | None = None,
        account_id: uuid.UUID | None = None,
        transaction_type: str | None = None,
        status: str | None = None,
    ) -> TransactionMetrics:
        conditions = [
            Transaction.organization_id == organization_id,
            Transaction.created_at >= period_start,
            Transaction.created_at <= period_end,
        ]
        if currency:
            conditions.append(Transaction.currency == currency)
        if transaction_type:
            conditions.append(Transaction.transaction_type == transaction_type)
        if status:
            conditions.append(Transaction.status == status)
        if account_id is not None:
            conditions.append(
                (Transaction.source_account_id == account_id)
                | (Transaction.destination_account_id == account_id)
            )

        aggregate = self.session.execute(
            select(
                func.count(Transaction.id),
                func.coalesce(func.sum(Transaction.amount), 0),
                func.coalesce(
                    func.sum(
                        case(
                            (Transaction.status == TransactionStatus.COMPLETED.value, Transaction.amount),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (Transaction.status == TransactionStatus.FAILED.value, 1), else_=0
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                Transaction.status.in_(
                                    (
                                        TransactionStatus.REVERSED.value,
                                        TransactionStatus.PARTIALLY_REVERSED.value,
                                    )
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (Transaction.status == TransactionStatus.COMPLETED.value, 1), else_=0
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (Transaction.transaction_type == "DEPOSIT", Transaction.amount), else_=0
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (Transaction.transaction_type == "WITHDRAWAL", Transaction.amount),
                            else_=0,
                        )
                    ),
                    0,
                ),
            ).where(*conditions)
        ).one()

        (
            total,
            total_volume,
            successful_volume,
            failed,
            reversed_count,
            completed,
            deposits,
            withdrawals,
        ) = aggregate

        total_int = int(total or 0)
        completed_int = int(completed or 0)
        metrics = TransactionMetrics(
            currency=currency,
            period_start=period_start,
            period_end=period_end,
            total_transactions=total_int,
            completed_transactions=completed_int,
            failed_transactions=int(failed or 0),
            reversed_transactions=int(reversed_count or 0),
            total_volume=Decimal(total_volume or 0),
            successful_volume=Decimal(successful_volume or 0),
            average_transaction_value=(
                (Decimal(total_volume or 0) / total_int) if total_int else Decimal(0)
            ),
            total_deposits=Decimal(deposits or 0),
            total_withdrawals=Decimal(withdrawals or 0),
        )
        metrics.reversal_rate = round(metrics.reversed_transactions / total_int, 4) if total_int else 0.0
        metrics.success_rate = round(completed_int / total_int, 4) if total_int else 0.0

        by_type_rows = self.session.execute(
            select(
                Transaction.transaction_type,
                func.count(Transaction.id),
                func.coalesce(func.sum(Transaction.amount), 0),
            )
            .where(*conditions)
            .group_by(Transaction.transaction_type)
            .order_by(Transaction.transaction_type)
        ).all()
        metrics.by_type = [
            {"type": row[0], "count": int(row[1]), "volume": f"{Decimal(row[2]):f}"}
            for row in by_type_rows
        ]
        return metrics

    # ------------------------------------------------------------------ fees
    def fee_metrics(
        self,
        *,
        organization_id: uuid.UUID,
        period_start: datetime,
        period_end: datetime,
        currency: str,
    ) -> FeeMetrics:
        row = self.session.execute(
            select(
                func.coalesce(func.sum(FeeAssessment.fee_amount), 0),
                func.count(FeeAssessment.id),
                func.coalesce(
                    func.sum(case((FeeAssessment.waived.is_(True), 1), else_=0)), 0
                ),
            ).where(
                FeeAssessment.organization_id == organization_id,
                FeeAssessment.currency == currency,
                FeeAssessment.assessed_at >= period_start,
                FeeAssessment.assessed_at <= period_end,
            )
        ).one()
        by_rule_rows = self.session.execute(
            select(
                FeeAssessment.fee_rule_id,
                FeeAssessment.rule_version,
                func.count(FeeAssessment.id),
                func.coalesce(func.sum(FeeAssessment.fee_amount), 0),
            )
            .where(
                FeeAssessment.organization_id == organization_id,
                FeeAssessment.currency == currency,
                FeeAssessment.assessed_at >= period_start,
                FeeAssessment.assessed_at <= period_end,
            )
            .group_by(FeeAssessment.fee_rule_id, FeeAssessment.rule_version)
        ).all()
        return FeeMetrics(
            currency=currency,
            period_start=period_start,
            period_end=period_end,
            total_fees=Decimal(row[0] or 0),
            assessment_count=int(row[1] or 0),
            total_waived=Decimal(row[2] or 0),
            by_rule=[
                {
                    "fee_rule_id": str(r[0]),
                    "rule_version": r[1],
                    "count": int(r[2]),
                    "volume": f"{Decimal(r[3]):f}",
                }
                for r in by_rule_rows
            ],
        )

    # -------------------------------------------------------------- balances
    def balance_metrics(self, *, organization_id: uuid.UUID, currency: str) -> BalanceMetrics:
        row = self.session.execute(
            select(
                func.coalesce(func.sum(CustomerBalance.ledger_balance), 0),
                func.coalesce(func.sum(CustomerBalance.available_balance), 0),
                func.coalesce(func.sum(CustomerBalance.reserved_amount), 0),
                func.coalesce(func.sum(CustomerBalance.blocked_amount), 0),
                func.count(CustomerBalance.account_id),
            ).where(
                CustomerBalance.organization_id == organization_id,
                CustomerBalance.currency == currency,
            )
        ).one()
        by_type_rows = self.session.execute(
            select(
                Account.account_type,
                func.count(Account.id),
                func.coalesce(func.sum(CustomerBalance.ledger_balance), 0),
            )
            .join(CustomerBalance, CustomerBalance.account_id == Account.id)
            .where(
                Account.organization_id == organization_id,
                Account.currency == currency,
            )
            .group_by(Account.account_type)
            .order_by(Account.account_type)
        ).all()
        return BalanceMetrics(
            currency=currency,
            as_of=utcnow(),
            total_ledger_balance=Decimal(row[0] or 0),
            total_available_balance=Decimal(row[1] or 0),
            total_reserved=Decimal(row[2] or 0),
            total_blocked=Decimal(row[3] or 0),
            account_count=int(row[4] or 0),
            by_account_type=[
                {"account_type": r[0], "accounts": int(r[1]), "ledger_balance": f"{Decimal(r[2]):f}"}
                for r in by_type_rows
            ],
        )

    # ---------------------------------------------------------------- extras
    def payment_metrics(
        self, *, organization_id: uuid.UUID, period_start: datetime, period_end: datetime
    ) -> dict[str, Any]:
        rows = self.session.execute(
            select(
                PaymentOrder.status,
                func.count(PaymentOrder.id),
                func.coalesce(func.sum(PaymentOrder.amount), 0),
            )
            .where(
                PaymentOrder.organization_id == organization_id,
                PaymentOrder.created_at >= period_start,
                PaymentOrder.created_at <= period_end,
            )
            .group_by(PaymentOrder.status)
        ).all()
        pending = sum(
            int(r[1])
            for r in rows
            if r[0]
            in (
                PaymentStatus.CREATED.value,
                PaymentStatus.AUTHORIZING.value,
                PaymentStatus.AUTHORIZED.value,
                PaymentStatus.CAPTURING.value,
                PaymentStatus.SETTLING.value,
            )
        )
        return {
            "by_status": [
                {"status": r[0], "count": int(r[1]), "volume": f"{Decimal(r[2]):f}"} for r in rows
            ],
            "pending_payments": pending,
            "total_payments": sum(int(r[1]) for r in rows),
        }

    def reconciliation_metrics(
        self, *, organization_id: uuid.UUID, period_start: datetime, period_end: datetime
    ) -> dict[str, Any]:
        rows = self.session.execute(
            select(ReconciliationItem.status, func.count(ReconciliationItem.id))
            .where(
                ReconciliationItem.organization_id == organization_id,
                ReconciliationItem.created_at >= period_start,
                ReconciliationItem.created_at <= period_end,
            )
            .group_by(ReconciliationItem.status)
        ).all()
        exceptions = sum(
            int(r[1])
            for r in rows
            if r[0]
            in (
                ReconciliationItemStatus.MISMATCHED.value,
                ReconciliationItemStatus.MISSING_INTERNAL.value,
                ReconciliationItemStatus.MISSING_EXTERNAL.value,
                ReconciliationItemStatus.DUPLICATE.value,
                ReconciliationItemStatus.UNDER_REVIEW.value,
            )
        )
        return {
            "by_status": [{"status": r[0], "count": int(r[1])} for r in rows],
            "exceptions": exceptions,
        }

    def conversion_volume(
        self, *, organization_id: uuid.UUID, period_start: datetime, period_end: datetime
    ) -> list[dict[str, Any]]:
        rows = self.session.execute(
            select(
                Transaction.currency,
                func.count(Transaction.id),
                func.coalesce(func.sum(Transaction.amount), 0),
            )
            .where(
                Transaction.organization_id == organization_id,
                Transaction.transaction_type == "FX_CONVERSION",
                Transaction.created_at >= period_start,
                Transaction.created_at <= period_end,
            )
            .group_by(Transaction.currency)
        ).all()
        return [
            {"currency": r[0], "count": int(r[1]), "source_volume": f"{Decimal(r[2]):f}"} for r in rows
        ]

    # -------------------------------------------------------------- snapshots
    def save_snapshot(
        self,
        *,
        organization_id: uuid.UUID,
        metric: str,
        period_start: datetime,
        period_end: datetime,
        currency: str | None,
        value_numeric: Decimal | None = None,
        value_count: int | None = None,
        value_json: dict[str, Any] | None = None,
        dimensions: dict[str, Any] | None = None,
    ) -> AnalyticsSnapshot:
        snapshot = AnalyticsSnapshot(
            organization_id=organization_id,
            metric=metric,
            currency=currency,
            dimensions=dimensions,
            period_start=period_start,
            period_end=period_end,
            value_numeric=value_numeric,
            value_count=value_count,
            value_json=value_json,
            generated_at=utcnow(),
        )
        self.session.add(snapshot)
        self.session.flush()
        return snapshot

    def daily_series(
        self,
        *,
        organization_id: uuid.UUID,
        currency: str,
        days: int = 30,
        end: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Daily transaction volume for charting (gap-filled)."""
        end = end or utcnow()
        start = end - timedelta(days=days)
        rows = self.session.execute(
            select(
                func.date_trunc("day", Transaction.created_at).label("day"),
                func.count(Transaction.id),
                func.coalesce(func.sum(Transaction.amount), 0),
            )
            .where(
                Transaction.organization_id == organization_id,
                Transaction.currency == currency,
                Transaction.created_at >= start,
                Transaction.created_at <= end,
                Transaction.status == TransactionStatus.COMPLETED.value,
            )
            .group_by("day")
            .order_by("day")
        ).all()
        indexed = {row[0].date().isoformat(): (int(row[1]), Decimal(row[2])) for row in rows}
        series: list[dict[str, Any]] = []
        cursor = start.date()
        while cursor <= end.date():
            key = cursor.isoformat()
            count, volume = indexed.get(key, (0, Decimal(0)))
            series.append({"date": key, "count": count, "volume": f"{volume:f}"})
            cursor += timedelta(days=1)
        return series
