"""Audit trail endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from ledgercore.api.dependencies import DbSession, OrganizationId, SettingsDep, require
from ledgercore.api.schemas import AuditLogResponse, PaginationParams
from ledgercore.modules.audit.service import AuditService
from ledgercore.shared.schemas import PageResponse, page_meta

router = APIRouter(prefix="/audit", tags=["Audit"])


@router.get(
    "/logs",
    response_model=PageResponse[AuditLogResponse],
    summary="Query the audit trail",
    description=(
        "Append-only audit records. Each row carries a hash chained to the "
        "previous one, so tampering with history is detectable."
    ),
)
def list_logs(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("audit:read")],
    pagination: Annotated[PaginationParams, Depends()],
    action: Annotated[str | None, Query()] = None,
    resource_type: Annotated[str | None, Query()] = None,
    resource_id: Annotated[str | None, Query()] = None,
    actor_id: Annotated[uuid.UUID | None, Query()] = None,
    date_from: Annotated[datetime | None, Query()] = None,
    date_to: Annotated[datetime | None, Query()] = None,
) -> PageResponse[AuditLogResponse]:
    rows, total = AuditService(session, settings).list_logs(
        organization_id=organization_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        actor_id=actor_id,
        date_from=date_from,
        date_to=date_to,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return PageResponse[AuditLogResponse](
        items=[AuditLogResponse.model_validate(r) for r in rows],
        meta=page_meta(total, pagination.page, pagination.page_size),
    )


@router.get(
    "/verify",
    summary="Verify the audit hash chain",
    description=(
        "Recomputes every entry hash and its link to the previous entry. A "
        "`valid=false` result means a record was modified or removed."
    ),
)
def verify_chain(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("audit:read")],
    limit: Annotated[int, Query(ge=1, le=20000)] = 5000,
) -> dict:
    valid, problems = AuditService(session, settings).verify_chain(organization_id, limit=limit)
    return {"valid": valid, "checked": limit, "problems": problems[:20]}
