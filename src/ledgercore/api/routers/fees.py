"""Fee rule and assessment endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from ledgercore.api.dependencies import DbSession, OrganizationId, SettingsDep, require
from ledgercore.api.schemas import FeeRuleCreateRequest, FeeRuleResponse, PaginationParams
from ledgercore.modules.audit.service import AuditService
from ledgercore.modules.fees.service import FeeService
from ledgercore.shared.schemas import PageResponse, page_meta

router = APIRouter(prefix="/fees", tags=["Fees"])


@router.get(
    "/rules",
    response_model=list[FeeRuleResponse],
    summary="List fee rules",
    description="Current pricing rules. Each rule has at least one immutable version.",
)
def list_fee_rules(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("fee:read")],
    active_only: Annotated[bool, Query()] = False,
) -> list[FeeRuleResponse]:
    rows = FeeService(session, settings).list_rules(organization_id, active_only=active_only)
    return [FeeRuleResponse.model_validate(r) for r in rows]


@router.post(
    "/rules",
    response_model=FeeRuleResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a fee rule",
    description=(
        "Creates a versioned pricing rule. Assessments always record the rule "
        "version they used, so publishing a new version never changes the "
        "economics of an already-processed transaction."
    ),
)
def create_fee_rule(
    payload: FeeRuleCreateRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("fee:write")],
) -> FeeRuleResponse:
    from ledgercore.modules.fees.models import FeeCalculationType

    rule = FeeService(session, settings).create_rule(
        organization_id=organization_id,
        code=payload.code,
        name=payload.name,
        currency=payload.currency,
        calculation_type=FeeCalculationType(payload.calculation_type),
        fixed_amount=payload.fixed_amount,
        percentage_rate=payload.percentage_rate,
        minimum_fee=payload.minimum_fee,
        maximum_fee=payload.maximum_fee,
        tiers=payload.tiers,
        transaction_type=payload.transaction_type,
        description=payload.description,
        created_by=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="fee_rule.created",
        resource_type="fee_rule",
        resource_id=rule.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"code": rule.code, "version": rule.current_version},
    )
    session.commit()
    return FeeRuleResponse.model_validate(rule)


@router.post(
    "/rules/{rule_id}/versions",
    response_model=dict,
    status_code=status.HTTP_201_CREATED,
    summary="Publish a new fee rule version",
    description=(
        "Appends an immutable version. Existing assessments keep pointing at the "
        "version that was in force when they were created."
    ),
)
def add_fee_version(
    rule_id,
    payload: dict,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("fee:write")],
) -> dict:
    from decimal import Decimal

    version = FeeService(session, settings).add_version(
        rule_id=rule_id,
        fixed_amount=Decimal(str(payload["fixed_amount"])) if "fixed_amount" in payload else None,
        percentage_rate=(
            Decimal(str(payload["percentage_rate"])) if "percentage_rate" in payload else None
        ),
        minimum_fee=Decimal(str(payload["minimum_fee"])) if "minimum_fee" in payload else None,
        maximum_fee=Decimal(str(payload["maximum_fee"])) if "maximum_fee" in payload else None,
        tiers=payload.get("tiers"),
        created_by=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="fee_rule.version_published",
        resource_type="fee_rule",
        resource_id=rule_id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"version": version.version},
    )
    session.commit()
    return {
        "fee_rule_id": str(rule_id),
        "version": version.version,
        "calculation_type": version.calculation_type,
        "fixed_amount": f"{version.fixed_amount:f}" if version.fixed_amount is not None else None,
        "percentage_rate": (
            f"{version.percentage_rate:f}" if version.percentage_rate is not None else None
        ),
    }


@router.get(
    "/assessments",
    response_model=PageResponse[dict],
    summary="List fee assessments",
    description="Frozen fee records, each tied to the rule version that produced it.",
)
def list_assessments(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("fee:read")],
    pagination: Annotated[PaginationParams, Depends()],
) -> PageResponse[dict]:
    service = FeeService(session, settings)
    rows = service.assessments(
        organization_id, limit=pagination.limit, offset=pagination.offset
    )
    from sqlalchemy import func, select

    from ledgercore.modules.fees.models import FeeAssessment

    total = session.execute(
        select(func.count(FeeAssessment.id)).where(
            FeeAssessment.organization_id == organization_id
        )
    ).scalar_one()
    return PageResponse[dict](
        items=[
            {
                "id": str(r.id),
                "fee_rule_id": str(r.fee_rule_id),
                "rule_version": r.rule_version,
                "base_amount": f"{r.base_amount:f}",
                "fee_amount": f"{r.fee_amount:f}",
                "currency": r.currency,
                "waived": r.waived,
                "transaction_id": str(r.transaction_id) if r.transaction_id else None,
                "assessed_at": r.assessed_at.isoformat(),
            }
            for r in rows
        ],
        meta=page_meta(int(total), pagination.page, pagination.page_size),
    )
