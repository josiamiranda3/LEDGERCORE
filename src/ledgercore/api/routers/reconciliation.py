"""Reconciliation endpoints: run, list, inspect and resolve exceptions."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from ledgercore.api.dependencies import DbSession, OrganizationId, SettingsDep, require
from ledgercore.api.schemas import (
    PaginationParams,
    ReconciliationItemResponse,
    ReconciliationResolveRequest,
    ReconciliationRunRequest,
    ReconciliationRunResponse,
)
from ledgercore.modules.audit.service import AuditService
from ledgercore.modules.reconciliation.models import (
    ReconciliationItemStatus,
    ReconciliationSource,
)
from ledgercore.modules.reconciliation.service import ReconciliationService
from ledgercore.shared.exceptions import ValidationError
from ledgercore.shared.schemas import PageResponse, page_meta

router = APIRouter(prefix="/reconciliation", tags=["Reconciliation"])


@router.post(
    "/runs",
    response_model=ReconciliationRunResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Run a reconciliation",
    description=(
        "Matches external settlement records against internal payments.\n\n"
        "Strategy: external reference first (confidence 1.000), then "
        "amount + currency + time-window (0.800) **only when exactly one candidate "
        "fits**. Anything ambiguous becomes `UNDER_REVIEW` instead of being matched "
        "automatically."),
)
def create_run(
    payload: ReconciliationRunRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reconciliation:write")],
) -> ReconciliationRunResponse:
    service = ReconciliationService(session, settings)
    records = []
    for index, raw in enumerate(payload.records):
        try:
            records.append(
                service._normalize(raw, source="api", line_no=index + 1)
            )
        except ValidationError as exc:
            raise ValidationError(
                f"record {index} is invalid: {exc.message}",
                code="reconciliation_record_invalid",
                details=exc.details,
            ) from exc

    run = service.run_with_records(
        organization_id=organization_id,
        source_type=ReconciliationSource(payload.source_type),
        external_records=records,
        period_start=payload.period_start,
        period_end=payload.period_end,
        provider_code=payload.provider_code,
        time_tolerance_seconds=payload.time_tolerance_seconds,
        amount_tolerance=payload.amount_tolerance,
        triggered_by=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="reconciliation.run",
        resource_type="reconciliation_run",
        resource_id=run.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"summary": run.summary},
    )
    session.commit()
    return ReconciliationRunResponse.model_validate(run)


@router.get(
    "/runs",
    response_model=PageResponse[ReconciliationRunResponse],
    summary="List reconciliation runs",
)
def list_runs(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reconciliation:read")],
    pagination: Annotated[PaginationParams, Depends()],
    run_status: Annotated[str | None, Query(alias="status")] = None,
) -> PageResponse[ReconciliationRunResponse]:
    rows, total = ReconciliationService(session, settings).list_runs(
        organization_id, status=run_status, limit=pagination.limit, offset=pagination.offset
    )
    return PageResponse[ReconciliationRunResponse](
        items=[ReconciliationRunResponse.model_validate(r) for r in rows],
        meta=page_meta(total, pagination.page, pagination.page_size),
    )


@router.get(
    "/runs/{run_id}",
    response_model=ReconciliationRunResponse,
    summary="Get a reconciliation run",
)
def get_run(
    run_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reconciliation:read")],
) -> ReconciliationRunResponse:
    return ReconciliationRunResponse.model_validate(
        ReconciliationService(session, settings).get_run(run_id, organization_id)
    )


@router.get(
    "/runs/{run_id}/items",
    response_model=list[ReconciliationItemResponse],
    summary="List reconciliation items",
    description=(
        "Items carry their result: MATCHED, MISMATCHED, MISSING_INTERNAL, "
        "MISSING_EXTERNAL, DUPLICATE, UNDER_REVIEW, RESOLVED or IGNORED."
    ),
)
def list_items(
    run_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reconciliation:read")],
    item_status: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ReconciliationItemResponse]:
    rows = ReconciliationService(session, settings).list_items(
        run_id, organization_id, status=item_status, limit=limit, offset=offset
    )
    return [ReconciliationItemResponse.model_validate(r) for r in rows]


@router.post(
    "/items/{item_id}/resolve",
    response_model=ReconciliationItemResponse,
    summary="Resolve a reconciliation exception",
    description=(
        "Manual handling of an exception. Every resolution writes an immutable "
        "exception log entry with the actor and the note."
    ),
)
def resolve_item(
    item_id: uuid.UUID,
    payload: ReconciliationResolveRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reconciliation:write")],
) -> ReconciliationItemResponse:
    item = ReconciliationService(session, settings).resolve_exception(
        item_id=item_id,
        organization_id=organization_id,
        resolution=ReconciliationItemStatus(payload.resolution),
        note=payload.note,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="reconciliation.item_resolved",
        resource_type="reconciliation_item",
        resource_id=item.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"status": item.status},
        justification=payload.note,
    )
    session.commit()
    return ReconciliationItemResponse.model_validate(item)


@router.post(
    "/ingest/csv",
    response_model=ReconciliationRunResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Reconcile from a CSV file",
    description=(
        "Parses a CSV with `external_reference, amount, currency, occurred_at` "
        "columns, validates every row and runs the reconciliation."
    ),
)
def ingest_csv(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reconciliation:write")],
    content: str,
    period_start: str,
    period_end: str,
    provider_code: str | None = None,
    time_tolerance_seconds: int = 300,
) -> ReconciliationRunResponse:
    from datetime import datetime

    service = ReconciliationService(session, settings)
    records = service.parse_csv(content)
    run = service.run_with_records(
        organization_id=organization_id,
        source_type=ReconciliationSource.CSV_FILE,
        external_records=records,
        period_start=datetime.fromisoformat(period_start),
        period_end=datetime.fromisoformat(period_end),
        provider_code=provider_code,
        time_tolerance_seconds=time_tolerance_seconds,
        triggered_by=principal.user.id,  # type: ignore[attr-defined]
    )
    session.commit()
    return ReconciliationRunResponse.model_validate(run)
