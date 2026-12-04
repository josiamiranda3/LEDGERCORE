"""Risk assessment endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from ledgercore.api.dependencies import DbSession, OrganizationId, SettingsDep, require
from ledgercore.api.schemas import PaginationParams, RiskAssessmentResponse, RiskReviewRequest
from ledgercore.modules.audit.service import AuditService
from ledgercore.modules.risk.service import RiskService
from ledgercore.shared.schemas import PageResponse, page_meta

router = APIRouter(prefix="/risk", tags=["Risk"])


@router.get(
    "/assessments",
    response_model=PageResponse[RiskAssessmentResponse],
    summary="List risk assessments",
    description=(
        "Each assessment stores the score, the level, the rules that fired and the "
        "evidence behind them. Decisions are fully explainable from stored data."
    ),
)
def list_assessments(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
    pagination: Annotated[PaginationParams, Depends()],
    level: Annotated[str | None, Query()] = None,
    decision: Annotated[str | None, Query()] = None,
    review_status: Annotated[str | None, Query()] = None,
) -> PageResponse[RiskAssessmentResponse]:
    rows, total = RiskService(session, settings).list_assessments(
        organization_id,
        level=level,
        decision=decision,
        review_status=review_status,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return PageResponse[RiskAssessmentResponse](
        items=[RiskAssessmentResponse.model_validate(r) for r in rows],
        meta=page_meta(total, pagination.page, pagination.page_size),
    )


@router.get(
    "/assessments/{assessment_id}",
    response_model=RiskAssessmentResponse,
    summary="Get a risk assessment",
)
def get_assessment(
    assessment_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
) -> RiskAssessmentResponse:
    return RiskAssessmentResponse.model_validate(
        RiskService(session, settings).get_assessment(assessment_id, organization_id)
    )


@router.get(
    "/assessments/{assessment_id}/events",
    summary="Rule events for an assessment",
    description="The individual rules that fired, with their weights and evidence.",
)
def get_events(
    assessment_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
) -> list[dict]:
    service = RiskService(session, settings)
    service.get_assessment(assessment_id, organization_id)
    return [
        {
            "rule_code": e.rule_code,
            "severity": e.severity,
            "weight": e.weight,
            "description": e.description,
            "evidence": e.evidence,
            "occurred_at": e.occurred_at.isoformat(),
        }
        for e in service.events_for(assessment_id)
    ]


@router.post(
    "/assessments/{assessment_id}/review",
    response_model=RiskAssessmentResponse,
    summary="Approve or reject a flagged assessment",
    description=(
        "Manual review of a REVIEW-level assessment. The reviewer, the decision and "
        "the note are persisted; nothing is deleted."
    ),
)
def review_assessment(
    assessment_id: uuid.UUID,
    payload: RiskReviewRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:review")],
) -> RiskAssessmentResponse:
    assessment = RiskService(session, settings).review(
        assessment_id=assessment_id,
        organization_id=organization_id,
        approved=payload.approved,
        note=payload.note,
        reviewer_id=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="risk.assessment_reviewed",
        resource_type="risk_assessment",
        resource_id=assessment.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"review_status": assessment.review_status},
        justification=payload.note,
    )
    session.commit()
    return RiskAssessmentResponse.model_validate(assessment)


@router.get(
    "/rules",
    summary="List active risk rules",
)
def list_rules(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
) -> list[dict]:
    rules = RiskService(session, settings).active_rules(organization_id)
    return [
        {
            "code": r.code,
            "name": r.name,
            "rule_type": r.rule_type,
            "severity": r.severity,
            "weight": r.weight,
            "config": r.config,
            "is_active": r.is_active,
            "organization_id": str(r.organization_id) if r.organization_id else None,
        }
        for r in rules
    ]
