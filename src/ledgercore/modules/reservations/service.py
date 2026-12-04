"""Reservation lifecycle service.

The one hard rule: value can never be released twice. Every terminal
transition is guarded by a conditional ``UPDATE ... WHERE status='ACTIVE'``
whose row count is the arbiter, so two concurrent release/expire/confirm calls
cannot both succeed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import Account, AccountStatus
from ledgercore.modules.balances.service import BalanceService
from ledgercore.modules.reservations.models import Reservation, ReservationEvent, ReservationStatus
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import ConflictError, NotFoundError, ValidationError
from ledgercore.shared.money import Money, quantize
from ledgercore.shared.observability.metrics import metrics


@dataclass(slots=True)
class ReservationResult:
    reservation: Reservation
    changed: bool


class ReservationService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.balances = BalanceService(session, self.settings)

    # ------------------------------------------------------------------ reads
    def get(self, reservation_id: uuid.UUID, organization_id: uuid.UUID) -> Reservation:
        reservation = self.session.get(Reservation, reservation_id)
        if reservation is None or reservation.organization_id != organization_id:
            raise NotFoundError(f"reservation {reservation_id} not found")
        return reservation

    def _event(
        self,
        reservation: Reservation,
        *,
        event_type: str,
        from_status: str | None,
        to_status: str,
        amount: Decimal | None = None,
        actor_id: uuid.UUID | None = None,
        reason: str | None = None,
    ) -> None:
        sequence = len(reservation.events) + 1
        reservation.events.append(
            ReservationEvent(
                reservation_id=reservation.id,
                sequence=sequence,
                event_type=event_type,
                from_status=from_status,
                to_status=to_status,
                amount=amount,
                actor_id=actor_id,
                reason=reason,
                occurred_at=utcnow(),
            )
        )

    # ----------------------------------------------------------------- create
    def create(
        self,
        *,
        organization_id: uuid.UUID,
        account_id: uuid.UUID,
        amount: Decimal,
        currency: str,
        ttl_seconds: int | None = None,
        purpose: str | None = None,
        reference_type: str | None = None,
        reference_id: uuid.UUID | None = None,
        created_by: uuid.UUID | None = None,
    ) -> Reservation:
        account = self.session.get(Account, account_id)
        if account is None or account.organization_id != organization_id:
            raise NotFoundError(f"account {account_id} not found")
        if account.status != AccountStatus.ACTIVE.value:
            raise ValidationError(
                "cannot reserve funds on a non-active account",
                code="account_not_operable",
                details={"status": account.status},
            )
        money = Money(quantize(amount, currency), currency)
        if not money.is_positive():
            raise ValidationError("reservation amount must be positive", code="amount_not_positive")
        if money.currency != account.currency:
            raise ValidationError(
                "reservation currency must match the account currency", code="currency_mismatch"
            )

        if reference_type and reference_id:
            existing = self.session.execute(
                select(Reservation).where(
                    Reservation.organization_id == organization_id,
                    Reservation.reference_type == reference_type,
                    Reservation.reference_id == reference_id,
                )
            ).scalar_one_or_none()
            if existing is not None:
                if existing.status == ReservationStatus.ACTIVE.value:
                    return existing
                raise ConflictError(
                    "a reservation for this reference already reached a terminal state",
                    code="reservation_reference_consumed",
                    details={"reservation_id": str(existing.id), "status": existing.status},
                )

        ttl = ttl_seconds or self.settings.reservation_default_ttl_seconds
        now = utcnow()
        reservation = Reservation(
            organization_id=organization_id,
            account_id=account.id,
            reference=f"RSV-{uuid.uuid4().hex[:20].upper()}",
            amount=money.amount,
            currency=money.currency,
            status=ReservationStatus.ACTIVE.value,
            purpose=purpose,
            reference_type=reference_type,
            reference_id=reference_id,
            expires_at=now + timedelta(seconds=ttl),
            created_by=created_by,
            version=1,
        )
        self.session.add(reservation)
        self.session.flush()
        self._event(
            reservation,
            event_type="reservation.created",
            from_status=None,
            to_status=ReservationStatus.ACTIVE.value,
            amount=money.amount,
            actor_id=created_by,
            reason=purpose,
        )

        # Holds available balance; over-reservation is rejected here.
        self.balances.apply(
            account,
            reserved_delta=money.amount,
            change_type="RESERVATION_HOLD",
            reference_type="reservation",
            reference_id=reservation.id,
            description=purpose,
        )
        enqueue_event(
            self.session,
            event_type=EventType.RESERVATION_CREATED,
            aggregate_type="reservation",
            aggregate_id=reservation.id,
            organization_id=organization_id,
            payload={
                "reservation_id": reservation.id,
                "account_id": account.id,
                "amount": str(money.amount),
                "currency": money.currency,
                "expires_at": reservation.expires_at,
            },
            settings=self.settings,
        )
        self.session.flush()
        return reservation

    # -------------------------------------------------------------- terminal
    def _claim_terminal(
        self,
        reservation: Reservation,
        *,
        from_status: str,
        to_status: ReservationStatus,
    ) -> bool:
        """Atomically move ACTIVE -> terminal; returns False if already moved."""
        result = self.session.execute(
            update(Reservation)
            .where(Reservation.id == reservation.id, Reservation.status == from_status)
            .values(status=to_status.value, version=Reservation.version + 1)
        )
        return bool(getattr(result, "rowcount", 0))

    def confirm(
        self,
        *,
        reservation_id: uuid.UUID,
        organization_id: uuid.UUID,
        transaction_id: uuid.UUID | None = None,
        actor_id: uuid.UUID | None = None,
        reason: str | None = None,
    ) -> Reservation:
        """Consume the hold. The caller posts the actual journal."""
        reservation = self.get(reservation_id, organization_id)
        if reservation.status != ReservationStatus.ACTIVE.value:
            raise ConflictError(
                f"reservation is {reservation.status} and cannot be confirmed",
                code="reservation_not_confirmable",
                details={"status": reservation.status},
            )
        if reservation.expires_at <= utcnow():
            raise ConflictError(
                "reservation has expired", code="reservation_expired"
            )
        if not self._claim_terminal(
            reservation, from_status=ReservationStatus.ACTIVE.value, to_status=ReservationStatus.CONFIRMED
        ):
            raise ConflictError(
                "reservation was already settled by a concurrent request",
                code="reservation_concurrent_settlement",
            )
        self.session.refresh(reservation)
        reservation.confirmed_at = utcnow()
        reservation.transaction_id = transaction_id
        self._event(
            reservation,
            event_type="reservation.confirmed",
            from_status=ReservationStatus.ACTIVE.value,
            to_status=ReservationStatus.CONFIRMED.value,
            amount=reservation.amount,
            actor_id=actor_id,
            reason=reason,
        )
        account = self.session.get(Account, reservation.account_id)
        if account is not None:
            self.balances.apply(
                account,
                reserved_delta=-Decimal(reservation.amount),
                change_type="RESERVATION_CONFIRMED",
                reference_type="reservation",
                reference_id=reservation.id,
                description=reason,
            )
        enqueue_event(
            self.session,
            event_type=EventType.RESERVATION_CONFIRMED,
            aggregate_type="reservation",
            aggregate_id=reservation.id,
            organization_id=organization_id,
            payload={
                "reservation_id": reservation.id,
                "transaction_id": transaction_id,
                "amount": str(reservation.amount),
            },
            settings=self.settings,
        )
        self.session.flush()
        return reservation

    def release(
        self,
        *,
        reservation_id: uuid.UUID,
        organization_id: uuid.UUID,
        reason: str,
        actor_id: uuid.UUID | None = None,
        cancel: bool = False,
    ) -> Reservation:
        reservation = self.get(reservation_id, organization_id)
        if reservation.status != ReservationStatus.ACTIVE.value:
            raise ConflictError(
                f"reservation is {reservation.status}; only ACTIVE holds can be released",
                code="reservation_not_releasable",
                details={"status": reservation.status},
            )
        target = ReservationStatus.CANCELLED if cancel else ReservationStatus.RELEASED
        if not self._claim_terminal(
            reservation, from_status=ReservationStatus.ACTIVE.value, to_status=target
        ):
            raise ConflictError(
                "reservation was already settled by a concurrent request",
                code="reservation_concurrent_settlement",
            )
        self.session.refresh(reservation)
        reservation.released_at = utcnow()
        reservation.release_reason = reason
        self._event(
            reservation,
            event_type="reservation.released",
            from_status=ReservationStatus.ACTIVE.value,
            to_status=target.value,
            amount=reservation.amount,
            actor_id=actor_id,
            reason=reason,
        )
        account = self.session.get(Account, reservation.account_id)
        if account is not None:
            self.balances.apply(
                account,
                reserved_delta=-Decimal(reservation.amount),
                change_type="RESERVATION_RELEASED",
                reference_type="reservation",
                reference_id=reservation.id,
                description=reason,
            )
        enqueue_event(
            self.session,
            event_type=EventType.RESERVATION_RELEASED,
            aggregate_type="reservation",
            aggregate_id=reservation.id,
            organization_id=organization_id,
            payload={"reservation_id": reservation.id, "amount": str(reservation.amount), "reason": reason},
            settings=self.settings,
        )
        self.session.flush()
        return reservation

    def expire_due(self, limit: int = 200) -> int:
        """Sweeper: expire ACTIVE reservations past their deadline.

        Uses a conditional UPDATE so an expired reservation can never release
        its hold twice, even if two workers sweep simultaneously.
        """
        now = utcnow()
        stmt = (
            select(Reservation)
            .where(
                Reservation.status == ReservationStatus.ACTIVE.value,
                Reservation.expires_at <= now,
            )
            .order_by(Reservation.expires_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        due = list(self.session.execute(stmt).scalars())
        expired = 0
        for reservation in due:
            if not self._claim_terminal(
                reservation,
                from_status=ReservationStatus.ACTIVE.value,
                to_status=ReservationStatus.EXPIRED,
            ):
                continue
            self.session.refresh(reservation)
            reservation.expired_at = now
            self._event(
                reservation,
                event_type="reservation.expired",
                from_status=ReservationStatus.ACTIVE.value,
                to_status=ReservationStatus.EXPIRED.value,
                amount=reservation.amount,
                reason="ttl elapsed",
            )
            account = self.session.get(Account, reservation.account_id)
            if account is not None:
                self.balances.apply(
                    account,
                    reserved_delta=-Decimal(reservation.amount),
                    change_type="RESERVATION_EXPIRED",
                    reference_type="reservation",
                    reference_id=reservation.id,
                    description="expired",
                )
            enqueue_event(
                self.session,
                event_type=EventType.RESERVATION_EXPIRED,
                aggregate_type="reservation",
                aggregate_id=reservation.id,
                organization_id=reservation.organization_id,
                payload={"reservation_id": reservation.id, "amount": str(reservation.amount)},
                settings=self.settings,
            )
            expired += 1
        if expired:
            metrics.reservations_expired_total.inc(expired)
        self.session.flush()
        return expired

    # ------------------------------------------------------------------ query
    def list_for_account(
        self, account_id: uuid.UUID, organization_id: uuid.UUID, *, active_only: bool = False
    ) -> list[Reservation]:
        stmt = select(Reservation).where(
            Reservation.account_id == account_id, Reservation.organization_id == organization_id
        )
        if active_only:
            stmt = stmt.where(Reservation.status == ReservationStatus.ACTIVE.value)
        return list(self.session.execute(stmt.order_by(Reservation.created_at.desc())).scalars())

