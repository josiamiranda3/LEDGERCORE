"""Read-only query contracts between the intelligence layer and the core.

This is the architectural firewall required by ADR-011: the intelligence layer
does **not** import core ORM models to query them directly. Instead it declares
small, typed, read-only queries here, and the core-side implementations live in
``ledgercore.modules.intelligence.adapters``.

Consequences:

* The core can rename or restructure its tables without breaking the AI layer,
  as long as the adapter is updated.
* Every AI read goes through one file, which is where tenant scoping and
  column minimisation are audited.
* Nothing in this module can write.

All dataclasses are deliberately plain: no ORM objects cross the boundary, so a
detached/lazy-loading surprise cannot leak into inference code.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable


# ---------------------------------------------------------------- projections
@dataclass(frozen=True, slots=True)
class TransactionProjection:
    """Minimal transaction view used for feature engineering.

    No holder names, documents or emails: only operational facts.
    """

    transaction_id: uuid.UUID
    organization_id: uuid.UUID
    reference: str
    transaction_type: str
    status: str
    amount: Decimal
    currency: str
    functional_amount: Decimal
    fee_amount: Decimal
    source_account_id: uuid.UUID | None
    destination_account_id: uuid.UUID | None
    created_at: datetime
    completed_at: datetime | None
    description: str | None = None


@dataclass(frozen=True, slots=True)
class AccountProjection:
    account_id: uuid.UUID
    organization_id: uuid.UUID
    account_type: str
    status: str
    currency: str
    opened_at: datetime
    ledger_balance: Decimal = Decimal(0)
    available_balance: Decimal = Decimal(0)
    reserved_amount: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class PaymentProjection:
    payment_id: uuid.UUID
    organization_id: uuid.UUID
    reference: str
    external_reference: str | None
    status: str
    amount: Decimal
    currency: str
    provider_code: str
    created_at: datetime
    settled_at: datetime | None = None
    source_account_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class ReconciliationItemProjection:
    item_id: uuid.UUID
    run_id: uuid.UUID
    organization_id: uuid.UUID
    status: str
    external_reference: str | None
    internal_reference: str | None
    external_amount: Decimal | None
    internal_amount: Decimal | None
    external_currency: str | None
    internal_currency: str | None
    external_occurred_at: datetime | None
    internal_occurred_at: datetime | None
    payment_id: uuid.UUID | None
    raw_external: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class AlertSourceProjection:
    """The core's own deterministic risk assessment, for contextual blending."""

    assessment_id: uuid.UUID
    organization_id: uuid.UUID
    transaction_id: uuid.UUID | None
    score: int
    level: str
    decision: str
    triggered_rules: list[dict[str, Any]] = field(default_factory=list)
    evaluated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DailyAggregate:
    """Pre-aggregated daily figures for behavioural and forecasting work."""

    day: str  # ISO date
    currency: str
    transaction_count: int
    total_volume: Decimal
    average_amount: Decimal
    max_amount: Decimal
    failed_count: int


# ------------------------------------------------------------------ protocols
@runtime_checkable
class CoreDataReader(Protocol):
    """Every read the intelligence layer is allowed to perform.

    Implementations must apply tenant scoping on every method, use bounded
    limits, and never return PII beyond the declared projections.
    """

    def transactions_for_account(
        self,
        organization_id: uuid.UUID,
        account_id: uuid.UUID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 500,
    ) -> list[TransactionProjection]: ...

    def recent_transactions(
        self,
        organization_id: uuid.UUID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 1000,
    ) -> list[TransactionProjection]: ...

    def transaction_by_id(
        self, organization_id: uuid.UUID, transaction_id: uuid.UUID
    ) -> TransactionProjection | None: ...

    def account(self, organization_id: uuid.UUID, account_id: uuid.UUID) -> AccountProjection | None: ...

    def accounts(self, organization_id: uuid.UUID, *, limit: int = 500) -> list[AccountProjection]: ...

    def payments(
        self,
        organization_id: uuid.UUID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 1000,
    ) -> list[PaymentProjection]: ...

    def reconciliation_items(
        self,
        organization_id: uuid.UUID,
        *,
        status: str | None = None,
        limit: int = 500,
    ) -> list[ReconciliationItemProjection]: ...

    def risk_assessments(
        self,
        organization_id: uuid.UUID,
        *,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list[AlertSourceProjection]: ...

    def daily_aggregates(
        self,
        organization_id: uuid.UUID,
        *,
        currency: str,
        days: int = 90,
        indicators: tuple[str, ...] = ("volume", "count"),
    ) -> list[DailyAggregate]: ...


__all__ = [
    "AccountProjection",
    "AlertSourceProjection",
    "CoreDataReader",
    "DailyAggregate",
    "PaymentProjection",
    "ReconciliationItemProjection",
    "TransactionProjection",
]
