"""Payment endpoints: create, capture, settle, refund, webhooks."""

from __future__ import annotations

import json
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, status

from ledgercore.api.dependencies import (
    DbSession,
    IdempotencyKey,
    OrganizationId,
    SettingsDep,
    require,
)
from ledgercore.api.schemas import (
    PaginationParams,
    PaymentCaptureRequest,
    PaymentCreateRequest,
    PaymentResponse,
    RefundCreateRequest,
    RefundResponse,
    WebhookResponse,
)
from ledgercore.modules.audit.service import AuditService
from ledgercore.modules.idempotency.service import IdempotencyEngine
from ledgercore.modules.payments.service import PaymentService
from ledgercore.shared.schemas import PageResponse, page_meta

router = APIRouter(prefix="/payments", tags=["Payments"])

webhook_router = APIRouter(prefix="/webhooks", tags=["Payments"])


@router.post(
    "",
    response_model=PaymentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a payment",
    description=(
        "Creates a payment order against a simulated provider. Authorization holds "
        "the amount through a reservation; capture converts the hold into a "
        "balanced journal. Two providers ship with different behaviour: "
        "`simulated_fast` (synchronous) and `simulated_slow` (asynchronous, "
        "settles on webhook).\n\n"
        "Force a deterministic outcome in tests with "
        "`metadata.simulate = DECLINED | TIMEOUT | PENDING | UNAVAILABLE`."
    ),
)
def create_payment(
    payload: PaymentCreateRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("payment:write")],
    idempotency_key: IdempotencyKey,
) -> PaymentResponse:
    service = PaymentService(session, settings)

    def _execute() -> tuple[int, dict, uuid.UUID | None]:
        result = service.create_payment(
            organization_id=organization_id,
            source_account_id=payload.source_account_id,
            amount=payload.amount,
            currency=payload.currency,
            provider_code=payload.provider_code,
            description=payload.description,
            destination_account_id=payload.destination_account_id,
            external_reference=payload.external_reference,
            idempotency_key=idempotency_key,
            metadata=payload.metadata,
            created_by=principal.user.id,  # type: ignore[attr-defined]
            auto_authorize=payload.auto_authorize,
        )
        return (
            status.HTTP_201_CREATED,
            PaymentResponse.model_validate(result.payment).model_dump(mode="json"),
            result.payment.id,
        )

    if idempotency_key:
        outcome = IdempotencyEngine(session, settings).execute(
            scope="payments",
            key=idempotency_key,
            payload=payload.model_dump(mode="json"),
            operation=_execute,
            organization_id=organization_id,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
            request_method="POST",
            request_path="/payments",
        )
        AuditService(session, settings).record(
            action="payment.created",
            resource_type="payment",
            resource_id=outcome.resource_id,
            organization_id=organization_id,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
            after_state={"idempotent_replay": outcome.replayed},
        )
        session.commit()
        return PaymentResponse.model_validate(outcome.response_body)

    _, body, _ = _execute()
    AuditService(session, settings).record(
        action="payment.created",
        resource_type="payment",
        resource_id=uuid.UUID(body["id"]),
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"amount": body["amount"], "status": body["status"]},
    )
    session.commit()
    return PaymentResponse.model_validate(body)


@router.get(
    "",
    response_model=PageResponse[PaymentResponse],
    summary="List payments",
)
def list_payments(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("payment:read")],
    pagination: Annotated[PaginationParams, Depends()],
    payment_status: Annotated[str | None, Query(alias="status")] = None,
    provider_code: Annotated[str | None, Query()] = None,
) -> PageResponse[PaymentResponse]:
    rows, total = PaymentService(session, settings).list_payments(
        organization_id=organization_id,
        status=payment_status,
        provider_code=provider_code,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return PageResponse[PaymentResponse](
        items=[PaymentResponse.model_validate(r) for r in rows],
        meta=page_meta(total, pagination.page, pagination.page_size),
    )


@router.get(
    "/{payment_id}",
    response_model=PaymentResponse,
    summary="Get a payment",
)
def get_payment(
    payment_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("payment:read")],
) -> PaymentResponse:
    return PaymentResponse.model_validate(
        PaymentService(session, settings).get_payment(payment_id, organization_id)
    )


@router.post(
    "/{payment_id}/capture",
    response_model=PaymentResponse,
    summary="Capture an authorized payment",
    description=(
        "Consumes the authorization hold and posts the capture journal "
        "(DEBIT customer / CREDIT clearing)."
    ),
)
def capture_payment(
    payment_id: uuid.UUID,
    payload: PaymentCaptureRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("payment:write")],
) -> PaymentResponse:
    result = PaymentService(session, settings).capture(
        payment_id=payment_id,
        organization_id=organization_id,
        amount=payload.amount,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="payment.captured",
        resource_type="payment",
        resource_id=payment_id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    session.commit()
    return PaymentResponse.model_validate(result.payment)


@router.post(
    "/{payment_id}/settle",
    response_model=PaymentResponse,
    summary="Settle a captured payment",
    description=(
        "Moves value from clearing to the settlement account, net of the provider "
        "fee, and books the provider cost as an expense."
    ),
)
def settle_payment(
    payment_id: uuid.UUID,
    payload: PaymentCaptureRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("payment:write")],
) -> PaymentResponse:
    result = PaymentService(session, settings).settle(
        payment_id=payment_id,
        organization_id=organization_id,
        provider_fee=payload.provider_fee,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="payment.settled",
        resource_type="payment",
        resource_id=payment_id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    session.commit()
    return PaymentResponse.model_validate(result.payment)


@router.post(
    "/{payment_id}/cancel",
    response_model=PaymentResponse,
    summary="Cancel a payment",
    description="Releases the authorization hold and closes the payment.",
)
def cancel_payment(
    payment_id: uuid.UUID,
    payload: dict,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("payment:write")],
) -> PaymentResponse:
    payment = PaymentService(session, settings).cancel(
        payment_id=payment_id,
        organization_id=organization_id,
        reason=str(payload.get("reason") or "cancelled by operator"),
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    session.commit()
    return PaymentResponse.model_validate(payment)


@router.post(
    "/{payment_id}/refunds",
    response_model=RefundResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Refund a payment (full or partial)",
    description=(
        "Refunds are bounded by the refundable amount and post a compensating "
        "journal (DEBIT clearing / CREDIT customer). Multiple partial refunds are "
        "accumulated; exceeding the original amount is rejected."
    ),
)
def refund_payment(
    payment_id: uuid.UUID,
    payload: RefundCreateRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("payment:write")],
    idempotency_key: IdempotencyKey,
) -> RefundResponse:
    service = PaymentService(session, settings)

    def _execute() -> tuple[int, dict, uuid.UUID | None]:
        refund = service.refund(
            payment_id=payment_id,
            organization_id=organization_id,
            amount=payload.amount,
            reason=payload.reason,
            idempotency_key=idempotency_key,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
        )
        return (
            status.HTTP_201_CREATED,
            RefundResponse.model_validate(refund).model_dump(mode="json"),
            refund.id,
        )

    if idempotency_key:
        outcome = IdempotencyEngine(session, settings).execute(
            scope=f"refund:{payment_id}",
            key=idempotency_key,
            payload=payload.model_dump(mode="json"),
            operation=_execute,
            organization_id=organization_id,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
            request_method="POST",
            request_path=f"/payments/{payment_id}/refunds",
        )
        AuditService(session, settings).record(
            action="payment.refunded",
            resource_type="payment",
            resource_id=payment_id,
            organization_id=organization_id,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
            justification=payload.reason,
        )
        session.commit()
        return RefundResponse.model_validate(outcome.response_body)

    _, body, _ = _execute()
    AuditService(session, settings).record(
        action="payment.refunded",
        resource_type="payment",
        resource_id=payment_id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        justification=payload.reason,
    )
    session.commit()
    return RefundResponse.model_validate(body)


@router.get(
    "/{payment_id}/refunds",
    response_model=list[RefundResponse],
    summary="List the refunds of a payment",
)
def list_refunds(
    payment_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("payment:read")],
) -> list[RefundResponse]:
    from sqlalchemy import select

    from ledgercore.modules.payments.models import Refund

    payment = PaymentService(session, settings).get_payment(payment_id, organization_id)
    rows = session.execute(
        select(Refund).where(Refund.payment_id == payment.id).order_by(Refund.created_at)
    ).scalars()
    return [RefundResponse.model_validate(r) for r in rows]


@webhook_router.post(
    "/{provider_code}",
    response_model=WebhookResponse,
    summary="Receive a provider webhook",
    description=(
        "Verifies the HMAC signature (`t=<ts>,v1=<hex>`) over the raw body with a "
        "replay window, then deduplicates by `(provider_code, external_event_id)`. "
        "Delivery is at-least-once, so duplicates are expected and harmless:\n\n"
        "* `200` with `processed=true` — first delivery, applied\n"
        "* `200` with `duplicate=true` — already seen, ignored"
    ),
)
async def receive_webhook(
    provider_code: str,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    x_webhook_signature: Annotated[str | None, Header(alias="X-Webhook-Signature")] = None,
) -> WebhookResponse:
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body or b"{}")
    except json.JSONDecodeError:
        from ledgercore.shared.exceptions import ValidationError

        raise ValidationError("webhook body is not valid JSON", code="webhook_invalid_json") from None

    service = PaymentService(session, settings)
    existing = None
    from sqlalchemy import select

    from ledgercore.modules.payments.models import WebhookEvent

    external_id = payload.get("event_id") or payload.get("id")
    if external_id:
        existing = session.execute(
            select(WebhookEvent).where(
                WebhookEvent.provider_code == provider_code,
                WebhookEvent.external_event_id == str(external_id),
            )
        ).scalar_one_or_none()

    event = service.process_webhook(
        provider_code=provider_code,
        payload=payload,
        raw_body=raw_body,
        signature=x_webhook_signature,
    )
    session.commit()
    return WebhookResponse(
        id=event.id,
        provider_code=event.provider_code,
        external_event_id=event.external_event_id,
        event_type=event.event_type,
        processed=event.processed,
        duplicate=existing is not None,
        processing_error=event.processing_error,
    )


@router.get(
    "/providers/available",
    summary="List available payment providers",
    description="Registered (simulated) provider integrations and their capabilities.",
)
def list_providers(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("payment:read")],
) -> list[dict]:
    from sqlalchemy import select

    from ledgercore.modules.payments.models import ProviderConfig

    rows = session.execute(
        select(ProviderConfig)
        .where(ProviderConfig.is_active.is_(True))
        .order_by(ProviderConfig.priority)
    ).scalars()
    return [
        {
            "code": p.code,
            "name": p.name,
            "provider_kind": p.provider_kind,
            "supports_partial_refund": p.supports_partial_refund,
            "supports_capture": p.supports_capture,
            "timeout_seconds": f"{p.timeout_seconds:f}",
        }
        for p in rows
    ]
