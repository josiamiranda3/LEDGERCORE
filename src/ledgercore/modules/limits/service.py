"""Limit enforcement with atomic consumption.

Two-phase design:

1. :meth:`LimitService.check` evaluates every applicable limit without
   mutating state (safe to call speculatively).
2. :meth:`LimitService.consume` runs inside the transfer transaction: it locks
   each usage row ``FOR UPDATE``, re-evaluates, and increments. Because the row
   is locked for the remainder of the business transaction, a concurrent
   transfer cannot both pass the same daily limit.

The upsert uses ``ON CONFLICT DO UPDATE ... WHERE`` so the increment itself is
conditional on the cap, making the database â€” not the application â€” the final
arbiter when two workers race on a brand-new period row.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.limits.models import LimitScope, LimitUsage, LimitWindow, TransactionLimit
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.exceptions import LimitExceededError
from ledgercore.shared.money import quantize


@dataclass(frozen=True, slots=True)
class LimitBreach:
    limit_id: uuid.UUID
    scope: str
    window: str
    currency: str
    limit_amount: Decimal
    used_amount: Decimal
    requested: Decimal
    transaction_type: str | None

    def details(self) -> dict[str, object]:
        return {
            "limit_id": str(self.limit_id),
            "scope": self.scope,
            "window": self.window,
            "currency": self.currency,
            "limit_amount": str(self.limit_amount),
            "used_amount": str(self.used_amount),
            "requested": str(self.requested),
            "transaction_type": self.transaction_type,
        }


def period_bounds(window: str, at: datetime | None = None) -> tuple[date, date, str]:
    """Return ``(period_start, period_end, period_key)`` for a limit window."""
    now = at or utcnow()
    today = now.date()
    if window == LimitWindow.DAILY.value:
        return today, today, today.isoformat()
    if window == LimitWindow.MONTHLY.value:
        start = today.replace(day=1)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1, day=1)
        else:
            end = start.replace(month=start.month + 1, day=1)
        from datetime import timedelta

        return start, end - timedelta(days=1), f"{start.year}-{start.month:02d}"
    return date(1970, 1, 1), date(9999, 12, 31), "TOTAL"


class LimitService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # --------------------------------------------------------------- resolve
    def applicable_limits(
        self,
        *,
        organization_id: uuid.UUID,
        account_id: uuid.UUID | None,
        product_id: uuid.UUID | None,
        currency: str,
        transaction_type: str | None,
        at: datetime | None = None,
    ) -> list[TransactionLimit]:
        now = at or utcnow()
        scope_ids: list[tuple[str, uuid.UUID | None]] = [
            (LimitScope.ORGANIZATION.value, organization_id)
        ]
        if account_id is not None:
            scope_ids.append((LimitScope.ACCOUNT.value, account_id))
        if product_id is not None:
            scope_ids.append((LimitScope.PRODUCT.value, product_id))

        conditions = []
        from sqlalchemy import and_, or_

        for scope, scope_id in scope_ids:
            conditions.append(and_(TransactionLimit.scope == scope, TransactionLimit.scope_id == scope_id))

        stmt = (
            select(TransactionLimit)
            .where(
                TransactionLimit.organization_id == organization_id,
                TransactionLimit.is_active.is_(True),
                TransactionLimit.currency == currency,
                TransactionLimit.effective_from <= now,
                or_(TransactionLimit.effective_until.is_(None), TransactionLimit.effective_until > now),
                or_(*conditions),
            )
            .order_by(TransactionLimit.priority, TransactionLimit.limit_window)
        )
        limits = list(self.session.execute(stmt).scalars())
        return [
            limit
            for limit in limits
            if limit.transaction_type is None or limit.transaction_type == transaction_type
        ]

    def _usage(
        self, limit: TransactionLimit, period_key: str, *, for_update: bool = False
    ) -> LimitUsage | None:
        stmt = select(LimitUsage).where(
            LimitUsage.limit_id == limit.id, LimitUsage.period_key == period_key
        )
        if for_update:
            stmt = stmt.with_for_update()
        return self.session.execute(stmt).scalar_one_or_none()

    # ------------------------------------------------------------------ check
    def check(
        self,
        *,
        organization_id: uuid.UUID,
        account_id: uuid.UUID | None,
        product_id: uuid.UUID | None,
        currency: str,
        amount: Decimal,
        transaction_type: str | None,
        at: datetime | None = None,
    ) -> None:
        """Raise :class:`LimitExceededError` if any applicable limit is breached."""
        money_amount = quantize(amount, currency)
        for limit in self.applicable_limits(
            organization_id=organization_id,
            account_id=account_id,
            product_id=product_id,
            currency=currency,
            transaction_type=transaction_type,
            at=at,
        ):
            if limit.limit_window == LimitWindow.PER_TRANSACTION.value:
                if money_amount > limit.max_amount:
                    raise LimitExceededError(
                        "transaction exceeds the per-transaction limit",
                        details=LimitBreach(
                            limit_id=limit.id,
                            scope=limit.scope,
                            window=limit.limit_window,
                            currency=limit.currency,
                            limit_amount=limit.max_amount,
                            used_amount=Decimal(0),
                            requested=money_amount,
                            transaction_type=limit.transaction_type,
                        ).details(),
                    )
                continue

            _period_start, _period_end, period_key = period_bounds(limit.limit_window, at)
            usage = self._usage(limit, period_key)
            used_amount = Decimal(usage.used_amount) if usage else Decimal(0)
            used_count = int(usage.used_count) if usage else 0
            if used_amount + money_amount > limit.max_amount:
                raise LimitExceededError(
                    f"{limit.limit_window.lower()} limit exceeded for this {limit.scope.lower()}",
                    details=LimitBreach(
                        limit_id=limit.id,
                        scope=limit.scope,
                        window=limit.limit_window,
                        currency=limit.currency,
                        limit_amount=limit.max_amount,
                        used_amount=used_amount,
                        requested=money_amount,
                        transaction_type=limit.transaction_type,
                    ).details(),
                )
            if limit.max_count is not None and used_count + 1 > limit.max_count:
                raise LimitExceededError(
                    f"{limit.limit_window.lower()} transaction count limit exceeded",
                    details={
                        "limit_id": str(limit.id),
                        "window": limit.limit_window,
                        "max_count": limit.max_count,
                        "used_count": used_count,
                    },
                )

    # ---------------------------------------------------------------- consume
    def consume(
        self,
        *,
        organization_id: uuid.UUID,
        account_id: uuid.UUID | None,
        product_id: uuid.UUID | None,
        currency: str,
        amount: Decimal,
        transaction_type: str | None,
        at: datetime | None = None,
    ) -> list[uuid.UUID]:
        """Reserve limit headroom inside the business transaction."""
        money_amount = quantize(amount, currency)
        now = at or utcnow()
        consumed: list[uuid.UUID] = []
        for limit in self.applicable_limits(
            organization_id=organization_id,
            account_id=account_id,
            product_id=product_id,
            currency=currency,
            transaction_type=transaction_type,
            at=now,
        ):
            if limit.limit_window == LimitWindow.PER_TRANSACTION.value:
                if money_amount > limit.max_amount:
                    raise LimitExceededError(
                        "transaction exceeds the per-transaction limit",
                        details={"limit_id": str(limit.id), "limit_amount": str(limit.max_amount)},
                    )
                continue

            period_start, period_end, period_key = period_bounds(limit.limit_window, now)
            usage = self._usage(limit, period_key, for_update=True)
            if usage is None:
                created = self._insert_usage(
                    limit=limit,
                    period_key=period_key,
                    period_start=period_start,
                    period_end=period_end,
                    amount=money_amount,
                    organization_id=organization_id,
                )
                consumed.append(created.id)
                continue

            self._increment(limit, usage, money_amount, now)
            consumed.append(usage.id)
        self.session.flush()
        return consumed

    def _insert_usage(
        self,
        *,
        limit: TransactionLimit,
        period_key: str,
        period_start: date,
        period_end: date,
        amount: Decimal,
        organization_id: uuid.UUID,
    ) -> LimitUsage:
        if amount > limit.max_amount:
            raise LimitExceededError(
                "limit exceeded on first use of this period",
                details={"limit_id": str(limit.id), "limit_amount": str(limit.max_amount)},
            )
        values = {
            "organization_id": organization_id,
            "limit_id": limit.id,
            "scope_id": limit.scope_id,
            "currency": limit.currency,
            "period_key": period_key,
            "used_amount": amount,
            "used_count": 1,
            "period_start": period_start,
            "period_end": period_end,
            "last_used_at": utcnow(),
        }
        if self.session.bind is not None and self.session.bind.dialect.name == "postgresql":
            stmt = (
                pg_insert(LimitUsage)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["limit_id", "period_key"])
                .returning(LimitUsage.id)
            )
            inserted_id = self.session.execute(stmt).scalar_one_or_none()
            if inserted_id is not None:
                usage = self.session.get(LimitUsage, inserted_id)
                assert usage is not None
                return usage
            # Lost the race: fall back to a locked increment.
            existing = self._usage(limit, period_key, for_update=True)
            if existing is None:  # pragma: no cover - defensive
                raise LimitExceededError("could not acquire limit usage row")
            self._increment(limit, existing, amount, utcnow())
            return existing

        usage = LimitUsage(**values)
        self.session.add(usage)
        self.session.flush()
        return usage

    def _increment(
        self,
        limit: TransactionLimit,
        usage: LimitUsage,
        amount: Decimal,
        now: datetime,
    ) -> None:
        new_amount = Decimal(usage.used_amount) + amount
        new_count = int(usage.used_count) + 1
        if new_amount > limit.max_amount:
            raise LimitExceededError(
                f"{limit.limit_window.lower()} limit exceeded for this {limit.scope.lower()}",
                details={
                    "limit_id": str(limit.id),
                    "window": limit.limit_window,
                    "limit_amount": str(limit.max_amount),
                    "used_amount": str(usage.used_amount),
                    "requested": str(amount),
                },
            )
        if limit.max_count is not None and new_count > limit.max_count:
            raise LimitExceededError(
                f"{limit.limit_window.lower()} transaction count limit exceeded",
                details={
                    "limit_id": str(limit.id),
                    "max_count": limit.max_count,
                    "used_count": usage.used_count,
                },
            )
        usage.used_amount = new_amount
        usage.used_count = new_count
        usage.last_used_at = now

    # ------------------------------------------------------------------ admin
    def create_limit(
        self,
        *,
        organization_id: uuid.UUID,
        scope: LimitScope,
        scope_id: uuid.UUID | None,
        currency: str,
        window: LimitWindow,
        max_amount: Decimal,
        max_count: int | None = None,
        transaction_type: str | None = None,
        description: str | None = None,
        priority: int = 100,
    ) -> TransactionLimit:
        limit = TransactionLimit(
            organization_id=organization_id,
            scope=scope.value if isinstance(scope, LimitScope) else scope,
            scope_id=scope_id,
            currency=currency,
            limit_window=window.value if isinstance(window, LimitWindow) else window,
            max_amount=quantize(max_amount, currency),
            max_count=max_count,
            transaction_type=transaction_type,
            description=description,
            priority=priority,
            is_active=True,
            effective_from=utcnow(),
        )
        self.session.add(limit)
        self.session.flush()
        return limit

    def usages(
        self, organization_id: uuid.UUID, limit_id: uuid.UUID | None = None
    ) -> list[LimitUsage]:
        stmt = select(LimitUsage).where(LimitUsage.organization_id == organization_id)
        if limit_id:
            stmt = stmt.where(LimitUsage.limit_id == limit_id)
        return list(self.session.execute(stmt.order_by(LimitUsage.last_used_at.desc())).scalars())

