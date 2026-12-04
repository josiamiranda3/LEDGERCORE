"""Reservation and limit endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from ledgercore.api.dependencies import DbSession, OrganizationId, SettingsDep, require
from ledgercore.api.schemas import (
    LimitResponse,
    LimitsCreateRequest,
    ReservationCreateRequest,
    ReservationReleaseRequest,
    ReservationResponse,
)
from ledgercore.modules.audit.service import AuditService
from ledgercore.modules.reservations.service import ReservationService

router = APIRouter(tags=["Reservations & Limits"])


@router.post(
    "/reservations",
    response_model=ReservationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Reserve funds",
    description=(
        "Holds part of the account's available balance so it cannot be spent "
        "twice. The hold does not post a journal: no value moves until the "
        "reservation is confirmed. Reservations expire automatically."
    ),
)
def create_reservation(
    payload: ReservationCreateRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reservation:write")],
) -> ReservationResponse:
    reservation = ReservationService(session, settings).create(
        organization_id=organization_id,
        account_id=payload.account_id,
        amount=payload.amount,
        currency=payload.currency,
        ttl_seconds=payload.ttl_seconds,
        purpose=payload.purpose,
        reference_type=payload.reference_type,
        reference_id=payload.reference_id,
        created_by=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="reservation.created",
        resource_type="reservation",
        resource_id=reservation.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"amount": f"{reservation.amount:f}", "status": reservation.status},
    )
    session.commit()
    return ReservationResponse.model_validate(reservation)


@router.get(
    "/reservations",
    response_model=list[ReservationResponse],
    summary="List reservations for an account",
)
def list_reservations(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reservation:read")],
    account_id: Annotated[uuid.UUID, Query()],
    active_only: Annotated[bool, Query()] = False,
) -> list[ReservationResponse]:
    rows = ReservationService(session, settings).list_for_account(
        account_id, organization_id, active_only=active_only
    )
    return [ReservationResponse.model_validate(r) for r in rows]


@router.get(
    "/reservations/{reservation_id}",
    response_model=ReservationResponse,
    summary="Get a reservation",
)
def get_reservation(
    reservation_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reservation:read")],
) -> ReservationResponse:
    return ReservationResponse.model_validate(
        ReservationService(session, settings).get(reservation_id, organization_id)
    )


@router.post(
    "/reservations/{reservation_id}/confirm",
    response_model=ReservationResponse,
    summary="Confirm a reservation",
    description=(
        "Consumes the hold. The caller is expected to have posted (or be about to "
        "post) the corresponding journal. Confirming an expired or already-settled "
        "reservation fails, so value is never released twice."
    ),
)
def confirm_reservation(
    reservation_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reservation:write")],
) -> ReservationResponse:
    reservation = ReservationService(session, settings).confirm(
        reservation_id=reservation_id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="reservation.confirmed",
        resource_type="reservation",
        resource_id=reservation.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    session.commit()
    return ReservationResponse.model_validate(reservation)


@router.post(
    "/reservations/{reservation_id}/release",
    response_model=ReservationResponse,
    summary="Release a reservation",
    description="Returns the held amount to the available balance.",
)
def release_reservation(
    reservation_id: uuid.UUID,
    payload: ReservationReleaseRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reservation:write")],
) -> ReservationResponse:
    reservation = ReservationService(session, settings).release(
        reservation_id=reservation_id,
        organization_id=organization_id,
        reason=payload.reason,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="reservation.released",
        resource_type="reservation",
        resource_id=reservation.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        justification=payload.reason,
    )
    session.commit()
    return ReservationResponse.model_validate(reservation)


@router.get(
    "/limits",
    response_model=list[LimitResponse],
    summary="List configured limits",
)
def list_limits(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:read")],
) -> list[LimitResponse]:
    from sqlalchemy import select

    from ledgercore.modules.limits.models import TransactionLimit

    rows = session.execute(
        select(TransactionLimit)
        .where(TransactionLimit.organization_id == organization_id)
        .order_by(TransactionLimit.priority)
    ).scalars()
    return [LimitResponse.model_validate(r) for r in rows]


@router.post(
    "/limits",
    response_model=LimitResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a limit",
    description=(
        "Defines a per-transaction, daily, monthly or total cap. Limits are "
        "consumed atomically inside the transfer transaction, so concurrent "
        "requests cannot both exceed the same daily cap."
    ),
)
def create_limit(
    payload: LimitsCreateRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:write")],
) -> LimitResponse:
    from ledgercore.modules.limits.models import LimitScope, LimitWindow
    from ledgercore.modules.limits.service import LimitService

    limit = LimitService(session, settings).create_limit(
        organization_id=organization_id,
        scope=LimitScope(payload.scope),
        scope_id=payload.scope_id or (
            organization_id if payload.scope == "ORGANIZATION" else None
        ),
        currency=payload.currency,
        window=LimitWindow(payload.window),
        max_amount=payload.max_amount,
        max_count=payload.max_count,
        transaction_type=payload.transaction_type,
        description=payload.description,
        priority=payload.priority,
    )
    AuditService(session, settings).record(
        action="limit.created",
        resource_type="limit",
        resource_id=limit.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"window": limit.limit_window, "max_amount": f"{limit.max_amount:f}"},
    )
    session.commit()
    return LimitResponse.model_validate(limit)


@router.get(
    "/limits/usage",
    summary="Current limit consumption",
)
def limit_usage(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:read")],
    limit_id: Annotated[uuid.UUID | None, Query()] = None,
) -> list[dict]:
    from ledgercore.modules.limits.service import LimitService

    rows = LimitService(session, settings).usages(organization_id, limit_id)
    return [
        {
            "limit_id": str(r.limit_id),
            "period_key": r.period_key,
            "used_amount": f"{r.used_amount:f}",
            "used_count": r.used_count,
            "currency": r.currency,
            "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
        }
        for r in rows
    ]
