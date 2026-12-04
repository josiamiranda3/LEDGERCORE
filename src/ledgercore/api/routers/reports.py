"""Reporting and analytics endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Query

from ledgercore.api.dependencies import DbSession, OrganizationId, SettingsDep, require
from ledgercore.api.schemas import (
    BalancesReportResponse,
    FeesReportResponse,
    TransactionReportResponse,
)
from ledgercore.modules.analytics.service import AnalyticsService
from ledgercore.shared.database.base import utcnow

router = APIRouter(prefix="/reports", tags=["Reports & Analytics"])


def _default_period(date_from: datetime | None, date_to: datetime | None) -> tuple[datetime, datetime]:
    end = date_to or utcnow()
    start = date_from or (end - timedelta(days=30))
    return start, end


@router.get(
    "/transactions",
    response_model=TransactionReportResponse,
    summary="Transaction volume report",
    description=(
        "Aggregates transaction counts, volumes, deposits, withdrawals, failure "
        "and reversal rates. Monetary aggregates are always scoped to one "
        "currency: amounts in different currencies are never summed."
    ),
)
def transaction_report(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
    currency: Annotated[str, Query(min_length=3, max_length=3)] = "BRL",
    date_from: Annotated[datetime | None, Query()] = None,
    date_to: Annotated[datetime | None, Query()] = None,
    account_id: Annotated[str | None, Query()] = None,
    transaction_type: Annotated[str | None, Query()] = None,
    tx_status: Annotated[str | None, Query(alias="status")] = None,
) -> TransactionReportResponse:
    import uuid as _uuid

    start, end = _default_period(date_from, date_to)
    metrics = AnalyticsService(session, settings).transaction_metrics(
        organization_id=organization_id,
        period_start=start,
        period_end=end,
        currency=currency.upper(),
        account_id=_uuid.UUID(account_id) if account_id else None,
        transaction_type=transaction_type,
        status=tx_status,
    )
    return TransactionReportResponse(
        currency=metrics.currency,
        period_start=metrics.period_start,
        period_end=metrics.period_end,
        total_transactions=metrics.total_transactions,
        completed_transactions=metrics.completed_transactions,
        failed_transactions=metrics.failed_transactions,
        reversed_transactions=metrics.reversed_transactions,
        total_volume=metrics.total_volume,
        successful_volume=metrics.successful_volume,
        average_transaction_value=metrics.average_transaction_value,
        total_deposits=metrics.total_deposits,
        total_withdrawals=metrics.total_withdrawals,
        reversal_rate=metrics.reversal_rate,
        success_rate=metrics.success_rate,
        by_type=metrics.by_type,
    )


@router.get(
    "/balances",
    response_model=BalancesReportResponse,
    summary="Balance report",
    description=(
        "Consolidated balances for one currency. The ledger balance is the "
        "accounting truth; available subtracts reservations and blocks."
    ),
)
def balances_report(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
    currency: Annotated[str, Query(min_length=3, max_length=3)] = "BRL",
) -> BalancesReportResponse:
    metrics = AnalyticsService(session, settings).balance_metrics(
        organization_id=organization_id, currency=currency.upper()
    )
    return BalancesReportResponse(
        currency=metrics.currency,
        as_of=metrics.as_of,
        total_ledger_balance=metrics.total_ledger_balance,
        total_available_balance=metrics.total_available_balance,
        total_reserved=metrics.total_reserved,
        total_blocked=metrics.total_blocked,
        account_count=metrics.account_count,
        by_account_type=metrics.by_account_type,
    )


@router.get(
    "/fees",
    response_model=FeesReportResponse,
    summary="Fee revenue report",
    description="Fee revenue computed from immutable, versioned assessments.",
)
def fees_report(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
    currency: Annotated[str, Query(min_length=3, max_length=3)] = "BRL",
    date_from: Annotated[datetime | None, Query()] = None,
    date_to: Annotated[datetime | None, Query()] = None,
) -> FeesReportResponse:
    start, end = _default_period(date_from, date_to)
    metrics = AnalyticsService(session, settings).fee_metrics(
        organization_id=organization_id,
        period_start=start,
        period_end=end,
        currency=currency.upper(),
    )
    return FeesReportResponse(
        currency=metrics.currency,
        period_start=metrics.period_start,
        period_end=metrics.period_end,
        total_fees=metrics.total_fees,
        total_waived=metrics.total_waived,
        assessment_count=metrics.assessment_count,
        by_rule=metrics.by_rule,
    )


@router.get(
    "/operations",
    summary="Operational KPIs",
    description=(
        "Pending payments, reconciliation exceptions and FX conversion volume. "
        "These are the operational indicators an on-call engineer watches."
    ),
)
def operations_report(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
    date_from: Annotated[datetime | None, Query()] = None,
    date_to: Annotated[datetime | None, Query()] = None,
) -> dict:
    start, end = _default_period(date_from, date_to)
    service = AnalyticsService(session, settings)
    return {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "payments": service.payment_metrics(
            organization_id=organization_id, period_start=start, period_end=end
        ),
        "reconciliation": service.reconciliation_metrics(
            organization_id=organization_id, period_start=start, period_end=end
        ),
        "fx_conversions": service.conversion_volume(
            organization_id=organization_id, period_start=start, period_end=end
        ),
    }


@router.get(
    "/daily-series",
    summary="Daily volume series",
    description="Gap-filled daily series for charting; every point is derived from committed transactions.",
)
def daily_series(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
    currency: Annotated[str, Query(min_length=3, max_length=3)] = "BRL",
    days: Annotated[int, Query(ge=1, le=365)] = 30,
) -> list[dict]:
    return AnalyticsService(session, settings).daily_series(
        organization_id=organization_id, currency=currency.upper(), days=days
    )
