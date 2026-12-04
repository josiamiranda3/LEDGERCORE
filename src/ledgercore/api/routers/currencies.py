"""Currency, exchange quote and conversion endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, status

from ledgercore.api.dependencies import DbSession, OrganizationId, Principal, SettingsDep, require
from ledgercore.api.schemas import (
    ConversionRequest,
    ConversionResponse,
    CurrencyResponse,
    ExchangeQuoteRequest,
    ExchangeQuoteResponse,
    ExchangeRateResponse,
)
from ledgercore.modules.audit.service import AuditService
from ledgercore.modules.currencies.fx import FXService
from ledgercore.modules.currencies.service import CurrencyService

router = APIRouter(tags=["Currencies & FX"])


@router.get(
    "/currencies",
    response_model=list[CurrencyResponse],
    summary="List currencies",
    description=(
        "Registered currencies with their decimal exponent. The exponent is the "
        "authority for the scale of any amount in that currency."
    ),
)
def list_currencies(
    session: DbSession,
    settings: SettingsDep,
    principal: Principal,
    active_only: Annotated[bool, Query()] = True,
) -> list[CurrencyResponse]:
    rows = CurrencyService(session, settings).list_currencies(active_only=active_only)
    return [CurrencyResponse.model_validate(r) for r in rows]


@router.get(
    "/currencies/rates",
    response_model=list[ExchangeRateResponse],
    summary="Exchange rate history",
)
def rate_history(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("fx:read")],
    base: Annotated[str, Query(min_length=3, max_length=3)],
    quote: Annotated[str, Query(min_length=3, max_length=3)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[ExchangeRateResponse]:
    service = CurrencyService(session, settings)
    rows = service.rate_history(base, quote, limit=limit)
    return [
        ExchangeRateResponse(
            base_currency=r.base_currency,
            quote_currency=r.quote_currency,
            rate=r.rate,
            source=str(r.source_id),
            quoted_at=r.quoted_at,
        )
        for r in rows
    ]


@router.post(
    "/exchange/quotes",
    response_model=ExchangeQuoteResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an exchange quote",
    description=(
        "Prices a conversion and freezes the applied rate, spread, fee and "
        "rounding for the quote's lifetime. Executing the conversion later uses "
        "exactly these numbers, so the customer sees no drift between quote and "
        "execution."
    ),
)
def create_quote(
    payload: ExchangeQuoteRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("fx:write")],
) -> ExchangeQuoteResponse:
    result = CurrencyService(session, settings).create_quote(
        organization_id=organization_id,
        source_currency=payload.source_currency,
        target_currency=payload.target_currency,
        source_amount=payload.source_amount,
        ttl_seconds=payload.ttl_seconds,
        spread_bps=payload.spread_bps,
        fee_rate=payload.fee_rate,
    )
    session.commit()
    return ExchangeQuoteResponse(
        quote_id=result.quote.id,
        source_currency=result.quote.source_currency,
        target_currency=result.quote.target_currency,
        source_amount=result.quote.source_amount,
        target_amount=result.quote.target_amount,
        applied_rate=result.quote.applied_rate,
        spread_bps=result.quote.spread_bps,
        fee_amount=result.quote.fee_amount,
        expires_at=result.quote.expires_at,
        status=result.quote.status,
    )


@router.get(
    "/exchange/quotes/{quote_id}",
    response_model=ExchangeQuoteResponse,
    summary="Get an exchange quote",
)
def get_quote(
    quote_id,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("fx:read")],
) -> ExchangeQuoteResponse:
    quote = CurrencyService(session, settings).get_quote(quote_id, organization_id)
    return ExchangeQuoteResponse(
        quote_id=quote.id,
        source_currency=quote.source_currency,
        target_currency=quote.target_currency,
        source_amount=quote.source_amount,
        target_amount=quote.target_amount,
        applied_rate=quote.applied_rate,
        spread_bps=quote.spread_bps,
        fee_amount=quote.fee_amount,
        expires_at=quote.expires_at,
        status=quote.status,
    )


@router.post(
    "/exchange/conversions",
    response_model=ConversionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Execute a currency conversion",
    description=(
        "Executes a quoted conversion. Two single-currency journals keep each "
        "ledger balanced while preserving the original amounts, currencies, "
        "applied rate and functional-currency value for full traceability."
    ),
)
def convert(
    payload: ConversionRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("fx:write")],
) -> ConversionResponse:
    result = FXService(session, settings).convert(
        organization_id=organization_id,
        quote_id=payload.quote_id,
        source_account_id=payload.source_account_id,
        target_account_id=payload.target_account_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        description=payload.description,
    )
    AuditService(session, settings).record(
        action="fx.conversion_completed",
        resource_type="transaction",
        resource_id=result.transaction_id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={
            "source": f"{result.source_amount} {result.source_currency}",
            "target": f"{result.target_amount} {result.target_currency}",
            "rate": f"{result.applied_rate:f}",
        },
    )
    session.commit()
    return ConversionResponse(
        transaction_id=result.transaction_id,
        reference=result.reference,
        quote_id=result.quote_id,
        source_currency=result.source_currency,
        source_amount=result.source_amount,
        target_currency=result.target_currency,
        target_amount=result.target_amount,
        applied_rate=result.applied_rate,
        spread_bps=result.spread_bps,
        fee_amount=result.fee_amount,
        journal_ids=result.journal_ids,
    )
