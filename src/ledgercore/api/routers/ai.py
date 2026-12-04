"""Financial Intelligence API.

Every endpoint here is **read-only over the financial core** and advisory by
design. None of them can create, modify, approve or reverse a financial fact.
Guardrails are:

* ``ai_enabled`` must be true for AI-backed endpoints (fraud scoring, behaviour,
  forecasting, training).
* RBAC permissions are checked per endpoint (``risk:read``, ``report:read``,
  ``reconciliation:read``, ``admin:manage``).
* Tenant scope always comes from the token.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select

from ledgercore.api.dependencies import (
    DbSession,
    OrganizationId,
    SettingsDep,
    require,
)
from ledgercore.api.schemas import PaginationParams
from ledgercore.api.schemas_ai import (
    AccountBehaviorResponse,
    AlertResponse,
    AlertReviewRequest,
    AnomalySummaryResponse,
    CandidateResponse,
    CandidateReviewRequest,
    ConversationCreateRequest,
    ConversationResponse,
    CopilotAnswerResponse,
    DriftResponse,
    EvaluationResponse,
    ForecastRequest,
    ForecastResponse,
    FraudScoreRequest,
    FraudScoreResponse,
    MessageRequest,
    MessageResponse,
    ModelResponse,
    ModelVersionResponse,
    PredictionResponse,
    ReconciliationSuggestRequest,
    ToolExecutionResponse,
    ToolSpecResponse,
    TrainRequest,
    TrainResponse,
    WindowProfileResponse,
)
from ledgercore.modules.intelligence.adapters import build_reader
from ledgercore.shared.exceptions import ValidationError
from ledgercore.shared.schemas import PageResponse, page_meta

router = APIRouter(prefix="/ai", tags=["Financial Intelligence"])


def _require_ai(settings: SettingsDep) -> None:
    if not settings.ai_enabled:
        raise ValidationError(
            "the financial intelligence layer is disabled; set ai_enabled=true to use it",
            code="ai_disabled",
        )


# --------------------------------------------------------------------- fraud
@router.post(
    "/fraud/score",
    response_model=FraudScoreResponse,
    summary="Score a transaction for fraud risk",
    description=(
        "Runs the deterministic rules and, when a serving model exists, the ML "
        "classifier and anomaly detector. The result is **advisory**: it never "
        "blocks, approves or moves money. The core risk engine remains the system "
        "of record for decisions."
    ),
)
def score_transaction(
    payload: FraudScoreRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
) -> FraudScoreResponse:
    _require_ai(settings)
    from ledgercore.modules.intelligence.fraud.service import FraudScoringService
    from ledgercore.shared.context import get_correlation_id
    from ledgercore.shared.exceptions import NotFoundError

    reader = build_reader(session)
    transaction = reader.transaction_by_id(organization_id, payload.transaction_id)
    if transaction is None:
        raise NotFoundError(f"transaction {payload.transaction_id} not found")

    outcome = FraudScoringService(session, settings).score_transaction(
        organization_id=organization_id,
        reader=reader,
        transaction=transaction,
        explain=payload.explain,
        create_alert=payload.create_alert,
        correlation_id=get_correlation_id(),
        actor_id=getattr(getattr(principal, "user", None), "id", None),
    )
    session.commit()
    return FraudScoreResponse(**outcome.as_dict())


@router.get(
    "/fraud/alerts",
    response_model=PageResponse[AlertResponse],
    summary="List AI risk alerts",
    description="Alerts are raised by a deterministic policy over AI output, never by the model itself.",
)
def list_alerts(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
    pagination: Annotated[PaginationParams, Depends()],
    alert_status: Annotated[str | None, Query(alias="status")] = None,
    severity: Annotated[str | None, Query()] = None,
) -> PageResponse[AlertResponse]:
    _require_ai(settings)
    from ledgercore.modules.intelligence.models import AIRiskAlert

    conditions = [AIRiskAlert.organization_id == organization_id]
    if alert_status:
        conditions.append(AIRiskAlert.status == alert_status.upper())
    if severity:
        conditions.append(AIRiskAlert.severity == severity.upper())
    total = session.execute(
        select(func.count(AIRiskAlert.id)).where(*conditions)
    ).scalar_one()
    rows = list(
        session.execute(
            select(AIRiskAlert)
            .where(*conditions)
            .order_by(AIRiskAlert.occurred_at.desc())
            .limit(pagination.limit)
            .offset(pagination.offset)
        ).scalars()
    )
    return PageResponse[AlertResponse](
        items=[AlertResponse.model_validate(r) for r in rows],
        meta=page_meta(int(total), pagination.page, pagination.page_size),
    )


@router.get(
    "/fraud/alerts/{alert_id}",
    response_model=AlertResponse,
    summary="Get one alert",
)
def get_alert(
    alert_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
) -> AlertResponse:
    _require_ai(settings)
    from ledgercore.modules.intelligence.models import AIRiskAlert
    from ledgercore.shared.exceptions import NotFoundError

    alert = session.get(AIRiskAlert, alert_id)
    if alert is None or alert.organization_id != organization_id:
        raise NotFoundError(f"alert {alert_id} not found")
    return AlertResponse.model_validate(alert)


@router.post(
    "/fraud/alerts/{alert_id}/review",
    response_model=AlertResponse,
    summary="Record a human review decision",
    description=(
        "Reviewing an alert records a human judgement. It never changes a "
        "transaction, a balance or a journal."
    ),
)
def review_alert(
    alert_id: uuid.UUID,
    payload: AlertReviewRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:review")],
) -> AlertResponse:
    _require_ai(settings)
    from ledgercore.modules.intelligence.models import AIRiskAlert
    from ledgercore.shared.database.base import utcnow
    from ledgercore.shared.exceptions import NotFoundError

    alert = session.get(AIRiskAlert, alert_id)
    if alert is None or alert.organization_id != organization_id:
        raise NotFoundError(f"alert {alert_id} not found")
    alert.status = payload.status
    alert.reviewed_by = principal.user.id  # type: ignore[attr-defined]
    alert.reviewed_at = utcnow()
    alert.review_note = payload.note[:1000]
    alert.resolution = payload.status
    session.flush()

    from ledgercore.modules.audit.service import AuditService

    AuditService(session, settings).record(
        action="ai.alert_reviewed",
        resource_type="ai_risk_alert",
        resource_id=alert.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"status": alert.status},
        justification=payload.note,
    )
    session.commit()
    return AlertResponse.model_validate(alert)


@router.get(
    "/fraud/transactions/{transaction_id}/explanation",
    summary="Explain the AI risk score of a transaction",
    description=(
        "Returns the SHAP contributions when available. SHAP shows how features "
        "influenced the model output; it does **not** establish causation."
    ),
)
def explain_transaction(
    transaction_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
) -> dict:
    _require_ai(settings)
    from ledgercore.modules.intelligence.models import AIExplanation, AIPrediction
    from ledgercore.shared.exceptions import NotFoundError

    prediction = session.execute(
        select(AIPrediction).where(
            AIPrediction.organization_id == organization_id,
            AIPrediction.subject_type == "transaction",
            AIPrediction.subject_id == transaction_id,
        )
    ).scalar_one_or_none()
    if prediction is None:
        raise NotFoundError(
            f"no AI prediction recorded for transaction {transaction_id}; "
            "score it first via POST /ai/fraud/score"
        )
    explanation = session.execute(
        select(AIExplanation)
        .where(AIExplanation.prediction_id == prediction.id)
        .order_by(AIExplanation.computed_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    return {
        "transaction_id": str(transaction_id),
        "prediction_id": str(prediction.id),
        "score": prediction.score,
        "risk_category": prediction.risk_category,
        "anomaly_score": float(prediction.anomaly_score) if prediction.anomaly_score is not None else None,
        "rules": prediction.triggered_rules or [],
        "summary": prediction.explanation_summary,
        "explanation": {
            "method": explanation.method,
            "top_features": explanation.top_features,
            "contributions": explanation.contributions,
            "narrative": explanation.narrative,
            "caveats": explanation.caveats,
            "is_reliable": explanation.is_reliable,
        }
        if explanation
        else None,
        "note": "Attributions describe influence on the model output, not causation.",
    }


@router.get(
    "/fraud/predictions",
    response_model=PageResponse[PredictionResponse],
    summary="List AI predictions",
)
def list_predictions(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
    pagination: Annotated[PaginationParams, Depends()],
    risk_category: Annotated[str | None, Query()] = None,
) -> PageResponse[PredictionResponse]:
    _require_ai(settings)
    from ledgercore.modules.intelligence.models import AIPrediction

    conditions = [AIPrediction.organization_id == organization_id]
    if risk_category:
        conditions.append(AIPrediction.risk_category == risk_category.upper())
    total = session.execute(
        select(func.count(AIPrediction.id)).where(*conditions)
    ).scalar_one()
    rows = list(
        session.execute(
            select(AIPrediction)
            .where(*conditions)
            .order_by(AIPrediction.evaluated_at.desc())
            .limit(pagination.limit)
            .offset(pagination.offset)
        ).scalars()
    )
    return PageResponse[PredictionResponse](
        items=[PredictionResponse.model_validate(r) for r in rows],
        meta=page_meta(int(total), pagination.page, pagination.page_size),
    )


# ---------------------------------------------------------- reconciliation
@router.post(
    "/reconciliation/suggest",
    response_model=list[CandidateResponse],
    summary="Suggest candidate matches for unreconciled items",
    description=(
        "Scores possible internal matches for external records. Suggestions are "
        "never applied automatically: currency mismatches block a pair, and "
        "near-tied candidates are flagged as ambiguous."
    ),
)
def suggest_candidates(
    payload: ReconciliationSuggestRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reconciliation:write")],
) -> list[CandidateResponse]:
    _require_ai(settings)
    from sqlalchemy import select as _select

    from ledgercore.modules.intelligence.models import AIReconciliationCandidate
    from ledgercore.modules.intelligence.reconciliation.matcher import (
        IntelligentReconciliationService,
    )
    from ledgercore.modules.reconciliation.models import ReconciliationItem

    reader = build_reader(session)
    conditions = [
        ReconciliationItem.organization_id == organization_id,
        ReconciliationItem.status.in_(
            ("MISSING_INTERNAL", "UNDER_REVIEW", "MISMATCHED")
        ),
    ]
    if payload.run_id is not None:
        conditions.append(ReconciliationItem.run_id == payload.run_id)
    items = list(
        session.execute(
            _select(ReconciliationItem).where(*conditions).limit(payload.limit)
        ).scalars()
    )

    service = IntelligentReconciliationService(session, settings)
    created: list[AIReconciliationCandidate] = []
    for item in items:
        projection = _to_item_projection(reader, organization_id, item)
        service.suggest_for_item(
            organization_id=organization_id,
            reader=reader,
            item=projection,
            max_candidates=payload.max_candidates_per_item,
        )
    session.flush()

    rows = list(
        session.execute(
            _select(AIReconciliationCandidate)
            .where(AIReconciliationCandidate.organization_id == organization_id)
            .order_by(AIReconciliationCandidate.created_at.desc())
            .limit(payload.limit * payload.max_candidates_per_item)
        ).scalars()
    )
    created = rows
    session.commit()
    return [_candidate_response(row) for row in created]


@router.get(
    "/reconciliation/candidates",
    response_model=PageResponse[CandidateResponse],
    summary="List reconciliation candidates",
)
def list_candidates(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reconciliation:read")],
    pagination: Annotated[PaginationParams, Depends()],
    candidate_status: Annotated[str | None, Query(alias="status")] = None,
    confidence: Annotated[str | None, Query()] = None,
) -> PageResponse[CandidateResponse]:
    _require_ai(settings)
    from ledgercore.modules.intelligence.reconciliation.matcher import (
        IntelligentReconciliationService,
    )

    rows, total = IntelligentReconciliationService(session, settings).list_candidates(
        organization_id,
        status=candidate_status.upper() if candidate_status else None,
        confidence=confidence.upper() if confidence else None,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return PageResponse[CandidateResponse](
        items=[_candidate_response(r) for r in rows],
        meta=page_meta(total, pagination.page, pagination.page_size),
    )


@router.get(
    "/reconciliation/candidates/{candidate_id}",
    response_model=CandidateResponse,
    summary="Get one reconciliation candidate",
)
def get_candidate(
    candidate_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reconciliation:read")],
) -> CandidateResponse:
    _require_ai(settings)
    from ledgercore.modules.intelligence.models import AIReconciliationCandidate
    from ledgercore.shared.exceptions import NotFoundError

    candidate = session.get(AIReconciliationCandidate, candidate_id)
    if candidate is None or candidate.organization_id != organization_id:
        raise NotFoundError(f"candidate {candidate_id} not found")
    return _candidate_response(candidate)


@router.post(
    "/reconciliation/candidates/{candidate_id}/review",
    response_model=CandidateResponse,
    summary="Accept or reject a suggested match",
    description=(
        "Records a human decision. It does not modify the reconciliation run, any "
        "journal, or any balance."
    ),
)
def review_candidate(
    candidate_id: uuid.UUID,
    payload: CandidateReviewRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("reconciliation:write")],
) -> CandidateResponse:
    _require_ai(settings)
    from ledgercore.modules.intelligence.reconciliation.matcher import (
        IntelligentReconciliationService,
    )

    candidate = IntelligentReconciliationService(session, settings).review(
        organization_id=organization_id,
        candidate_id=candidate_id,
        accepted=payload.accepted,
        note=payload.note,
        reviewer_id=principal.user.id,  # type: ignore[attr-defined]
    )
    from ledgercore.modules.audit.service import AuditService

    AuditService(session, settings).record(
        action="ai.reconciliation_candidate_reviewed",
        resource_type="ai_reconciliation_candidate",
        resource_id=candidate.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"status": candidate.status},
        justification=payload.note,
    )
    session.commit()
    return _candidate_response(candidate)


def _to_item_projection(reader, organization_id, item):
    from ledgercore.modules.intelligence.contracts import ReconciliationItemProjection

    return ReconciliationItemProjection(
        item_id=item.id,
        run_id=item.run_id,
        organization_id=item.organization_id,
        status=item.status,
        external_reference=item.external_reference,
        internal_reference=item.internal_reference,
        external_amount=item.external_amount,
        internal_amount=item.internal_amount,
        external_currency=item.external_currency,
        internal_currency=item.internal_currency,
        external_occurred_at=item.external_occurred_at,
        internal_occurred_at=item.internal_occurred_at,
        payment_id=item.payment_id,
        raw_external=item.raw_external,
    )


def _candidate_response(row) -> CandidateResponse:
    return CandidateResponse(
        id=row.id,
        external_reference=row.external_reference,
        internal_reference=row.internal_reference,
        internal_payment_id=row.internal_payment_id,
        score=row.score,
        confidence=row.confidence,
        status=row.status,
        factors=row.factors or [],
        explanation=row.explanation,
        blocking_issues=row.blocking_issues,
        reviewed_at=row.reviewed_at,
        review_note=row.review_note,
    )


# ------------------------------------------------------------ behavioural
@router.get(
    "/behavior/accounts/{account_id}",
    response_model=AccountBehaviorResponse,
    summary="Behavioural profile for one account",
    description=(
        "Operational patterns across configurable windows (1h, 24h, 7d, 30d). "
        "Profiles are recomputed from transaction history; low-volume windows are "
        "marked unreliable instead of being reported as insight."
    ),
)
def account_behavior(
    account_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:read")],
) -> AccountBehaviorResponse:
    _require_ai(settings)
    from ledgercore.modules.intelligence.behavior.analytics import (
        BehavioralIntelligenceService,
    )

    reader = build_reader(session)
    profiles = BehavioralIntelligenceService(session, settings).profile_account(
        organization_id=organization_id, reader=reader, account_id=account_id
    )
    session.commit()
    payloads = [p.as_dict() for p in profiles.values()]
    return AccountBehaviorResponse(
        account_id=account_id,
        currency=payloads[0]["currency"] if payloads else "BRL",
        windows=[WindowProfileResponse(**p) for p in payloads],
    )


@router.get(
    "/behavior/accounts/{account_id}/anomalies",
    response_model=list[AnomalySummaryResponse],
    summary="Behavioural anomalies for one account",
)
def account_anomalies(
    account_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:read")],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[AnomalySummaryResponse]:
    _require_ai(settings)
    from ledgercore.modules.intelligence.behavior.analytics import (
        BehavioralIntelligenceService,
    )

    rows = BehavioralIntelligenceService(session, settings).anomalies(
        organization_id, account_id=account_id, limit=limit
    )
    return [AnomalySummaryResponse(**row) for row in rows]


@router.get(
    "/behavior/indicators",
    response_model=list[AnomalySummaryResponse],
    summary="Tenant-wide behavioural anomalies",
)
def behavior_indicators(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:read")],
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> list[AnomalySummaryResponse]:
    _require_ai(settings)
    from ledgercore.modules.intelligence.behavior.analytics import (
        BehavioralIntelligenceService,
    )

    rows = BehavioralIntelligenceService(session, settings).anomalies(
        organization_id, limit=limit
    )
    return [AnomalySummaryResponse(**row) for row in rows]


# ------------------------------------------------------------- forecasting
@router.post(
    "/forecast",
    response_model=ForecastResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Generate an operational forecast",
    description=(
        "Backtests baseline and exponential smoothing on the account's own daily "
        "series, then reports the better one. Refuses to forecast when history is "
        "insufficient."
    ),
)
def create_forecast(
    payload: ForecastRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
) -> ForecastResponse:
    _require_ai(settings)
    from ledgercore.modules.intelligence.forecasting.service import ForecastingService

    reader = build_reader(session)
    service = ForecastingService(session, settings)
    result = service.forecast(
        organization_id=organization_id,
        reader=reader,
        indicator=payload.indicator,
        currency=payload.currency,
        horizon_days=payload.horizon_days,
        history_days=payload.history_days,
        requested_by=principal.user.id,  # type: ignore[attr-defined]
    )
    session.commit()
    payload_dict = result.as_dict()
    payload_dict["forecast_id"] = None
    return ForecastResponse(**payload_dict)


@router.get(
    "/forecast",
    response_model=PageResponse[dict],
    summary="List stored forecasts",
)
def list_forecasts(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
    pagination: Annotated[PaginationParams, Depends()],
    indicator: Annotated[str | None, Query()] = None,
) -> PageResponse[dict]:
    _require_ai(settings)
    from ledgercore.modules.intelligence.forecasting.service import ForecastingService

    rows, total = ForecastingService(session, settings).list_forecasts(
        organization_id, indicator=indicator, limit=pagination.limit, offset=pagination.offset
    )
    return PageResponse[dict](
        items=[
            {
                "forecast_id": str(r.id),
                "indicator": r.indicator,
                "currency": r.currency,
                "horizon_days": r.horizon_days,
                "algorithm": r.algorithm,
                "total_predicted": f"{r.total_predicted:f}" if r.total_predicted is not None else None,
                "metrics": r.metrics,
                "baseline_metrics": r.baseline_metrics,
                "is_reliable": r.is_reliable,
                "limitations": r.limitations,
                "generated_at": r.generated_at.isoformat(),
            }
            for r in rows
        ],
        meta=page_meta(total, pagination.page, pagination.page_size),
    )


@router.get(
    "/forecast/{forecast_id}",
    response_model=ForecastResponse,
    summary="Get one stored forecast",
)
def get_forecast(
    forecast_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
) -> ForecastResponse:
    _require_ai(settings)
    from ledgercore.modules.intelligence.forecasting.service import ForecastingService

    record = ForecastingService(session, settings).get(organization_id, forecast_id)
    return ForecastResponse(
        forecast_id=record.id,
        indicator=record.indicator,
        currency=record.currency,
        horizon_days=record.horizon_days,
        algorithm=record.algorithm,
        points=record.points or [],
        total_predicted=float(record.total_predicted or 0),
        metrics=record.metrics or {},
        baseline_metrics=record.baseline_metrics or {},
        is_reliable=record.is_reliable,
        limitations=record.limitations or "",
        history_days=0,
    )


@router.get(
    "/forecast-accuracy",
    summary="Forecast accuracy summary",
)
def forecast_metrics(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
) -> dict:
    _require_ai(settings)
    from ledgercore.modules.intelligence.models import AIForecast

    rows = list(
        session.execute(
            select(AIForecast)
            .where(AIForecast.organization_id == organization_id)
            .order_by(AIForecast.generated_at.desc())
            .limit(50)
        ).scalars()
    )
    by_indicator: dict[str, list[dict]] = {}
    for row in rows:
        by_indicator.setdefault(row.indicator, []).append(row.metrics or {})
    return {
        "forecast_count": len(rows),
        "by_indicator": {
            indicator: {"runs": len(items), "last_metrics": items[0] if items else {}}
            for indicator, items in by_indicator.items()
        },
        "note": "Metrics come from temporal backtesting; see each forecast's limitations.",
    }


# ----------------------------------------------------------------- copilot
@router.get(
    "/copilot/tools",
    response_model=list[ToolSpecResponse],
    summary="List the copilot's permitted tools",
)
def list_tools(
    settings: SettingsDep, principal: Annotated[object, require("report:read")]
) -> list[ToolSpecResponse]:
    from ledgercore.modules.intelligence.copilot.tools import TOOL_SPECS

    return [
        ToolSpecResponse(
            name=spec.name,
            description=spec.description,
            permission=spec.required_permission,
            arguments=spec.argument_model.model_json_schema(),
        )
        for spec in TOOL_SPECS
    ]


@router.post(
    "/copilot/conversations",
    response_model=ConversationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Start a copilot conversation",
    description=(
        "The copilot is read-only and advisory. It answers from typed tools scoped "
        "to your tenant and permissions, and it never performs financial actions."
    ),
)
def create_conversation(
    payload: ConversationCreateRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
) -> ConversationResponse:
    from ledgercore.modules.intelligence.copilot.service import CopilotService

    conversation = CopilotService(session, settings).create_conversation(
        organization_id=organization_id,
        user_id=principal.user.id,  # type: ignore[attr-defined]
        title=payload.title,
    )
    session.commit()
    return ConversationResponse.model_validate(conversation)


@router.get(
    "/copilot/conversations",
    response_model=PageResponse[ConversationResponse],
    summary="List conversations",
)
def list_conversations(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
    pagination: Annotated[PaginationParams, Depends()],
) -> PageResponse[ConversationResponse]:
    from ledgercore.modules.intelligence.copilot.service import CopilotService

    rows, total = CopilotService(session, settings).list_conversations(
        organization_id=organization_id, limit=pagination.limit, offset=pagination.offset
    )
    return PageResponse[ConversationResponse](
        items=[ConversationResponse.model_validate(r) for r in rows],
        meta=page_meta(total, pagination.page, pagination.page_size),
    )


@router.get(
    "/copilot/conversations/{conversation_id}",
    summary="Get a conversation with its messages",
)
def get_conversation(
    conversation_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
) -> dict:
    from ledgercore.modules.intelligence.copilot.service import CopilotService

    service = CopilotService(session, settings)
    conversation = service.get_conversation(
        organization_id=organization_id, conversation_id=conversation_id
    )
    return {
        "conversation": ConversationResponse.model_validate(conversation).model_dump(mode="json"),
        "messages": [
            MessageResponse.model_validate(m).model_dump(mode="json")
            for m in service.messages(conversation_id)
        ],
    }


@router.post(
    "/copilot/conversations/{conversation_id}/messages",
    response_model=CopilotAnswerResponse,
    summary="Ask the copilot a question",
    description=(
        "Answers using typed, permission-checked, read-only tools. Content from "
        "transaction descriptions and other data is treated as untrusted and can "
        "never act as instructions."
    ),
)
def post_message(
    conversation_id: uuid.UUID,
    payload: MessageRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
) -> CopilotAnswerResponse:
    from ledgercore.modules.intelligence.copilot.service import CopilotService
    from ledgercore.shared.context import get_correlation_id

    reader = build_reader(session)
    answer = CopilotService(session, settings).ask(
        organization_id=organization_id,
        conversation_id=conversation_id,
        question=payload.content,
        reader=reader,
        permissions=principal.permissions,  # type: ignore[attr-defined]
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        correlation_id=get_correlation_id(),
    )
    session.commit()
    return CopilotAnswerResponse(**answer.as_dict())


@router.get(
    "/copilot/tool-executions",
    response_model=PageResponse[ToolExecutionResponse],
    summary="Audit trail of copilot tool calls",
)
def list_tool_executions(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("audit:read")],
    pagination: Annotated[PaginationParams, Depends()],
) -> PageResponse[ToolExecutionResponse]:
    from ledgercore.modules.intelligence.models import AIToolExecution

    conditions = [AIToolExecution.organization_id == organization_id]
    total = session.execute(
        select(func.count(AIToolExecution.id)).where(*conditions)
    ).scalar_one()
    rows = list(
        session.execute(
            select(AIToolExecution)
            .where(*conditions)
            .order_by(AIToolExecution.executed_at.desc())
            .limit(pagination.limit)
            .offset(pagination.offset)
        ).scalars()
    )
    return PageResponse[ToolExecutionResponse](
        items=[ToolExecutionResponse.model_validate(r) for r in rows],
        meta=page_meta(int(total), pagination.page, pagination.page_size),
    )


# ------------------------------------------------------------- model mgmt
@router.get(
    "/models",
    response_model=list[ModelResponse],
    summary="List registered models and their versions",
)
def list_models(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
) -> list[ModelResponse]:
    from ledgercore.modules.intelligence.mlops.registry import ModelRegistryService

    registry = ModelRegistryService(session, settings)
    models = registry.list_models(organization_id=organization_id)
    return [
        ModelResponse(
            id=model.id,
            code=model.code,
            name=model.name,
            description=model.description,
            model_kind=model.model_kind,
            task=model.task,
            is_active=model.is_active,
            versions=[
                ModelVersionResponse.model_validate(v) for v in registry.versions(model.id)
            ],
        )
        for model in models
    ]


@router.get(
    "/models/{model_id}",
    response_model=ModelResponse,
    summary="Get one model with its versions",
)
def get_model(
    model_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
) -> ModelResponse:
    from ledgercore.modules.intelligence.mlops.registry import ModelRegistryService

    registry = ModelRegistryService(session, settings)
    model = registry.get_model(model_id)
    return ModelResponse(
        id=model.id,
        code=model.code,
        name=model.name,
        description=model.description,
        model_kind=model.model_kind,
        task=model.task,
        is_active=model.is_active,
        versions=[ModelVersionResponse.model_validate(v) for v in registry.versions(model.id)],
    )


@router.get(
    "/models/{model_id}/versions",
    response_model=list[ModelVersionResponse],
    summary="List model versions",
)
def list_versions(
    model_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
) -> list[ModelVersionResponse]:
    from ledgercore.modules.intelligence.mlops.registry import ModelRegistryService

    return [
        ModelVersionResponse.model_validate(v)
        for v in ModelRegistryService(session, settings).versions(model_id)
    ]


@router.get(
    "/models/{model_id}/metrics",
    response_model=list[EvaluationResponse],
    summary="Evaluation history for a model",
)
def model_metrics(
    model_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
) -> list[EvaluationResponse]:
    from ledgercore.modules.intelligence.mlops.registry import ModelRegistryService
    from ledgercore.modules.intelligence.models import AIEvaluation

    registry = ModelRegistryService(session, settings)
    versions = registry.versions(model_id)
    if not versions:
        return []
    rows = list(
        session.execute(
            select(AIEvaluation)
            .where(AIEvaluation.model_version_id.in_([v.id for v in versions]))
            .order_by(AIEvaluation.evaluated_at.desc())
            .limit(50)
        ).scalars()
    )
    return [EvaluationResponse.model_validate(r) for r in rows]


@router.post(
    "/models/{model_id}/evaluate",
    response_model=dict,
    summary="Re-evaluate the serving version on a fresh held-out split",
    description=(
        "Regenerates a deterministic dataset, splits it entity-wise, and scores the "
        "currently serving artefact. The result is persisted as an evaluation."
    ),
)
def evaluate_model(
    model_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("admin:manage")],
) -> dict:
    _require_ai(settings)
    from pathlib import Path

    import numpy as np

    from ledgercore.modules.intelligence.data.synthetic import (
        SplitStrategy,
        generate_dataset,
        split_dataset,
    )
    from ledgercore.modules.intelligence.features.engineering import rows_to_matrix
    from ledgercore.modules.intelligence.mlops.registry import ModelRegistryService
    from ledgercore.modules.intelligence.training.pipeline import (
        anomaly_metrics,
        classification_metrics,
        load_model,
    )

    registry = ModelRegistryService(session, settings)
    model = registry.get_model(model_id)
    versions = registry.versions(model.id)
    if not versions:
        raise ValidationError("model has no versions", code="model_without_versions")
    serving = next((v for v in versions if v.is_serving), versions[0])
    if not serving.artifact_path or not Path(serving.artifact_path).exists():
        raise ValidationError(
            "the serving artefact is not available on disk",
            code="artifact_missing",
            details={"artifact_path": serving.artifact_path},
        )

    dataset = generate_dataset(seed=settings.ai_default_model_seed + 1, n_entities=120, days=120)
    split = split_dataset(dataset.rows, strategy=SplitStrategy.ENTITY)
    X_test = rows_to_matrix(split.test)
    loaded = load_model(serving.artifact_path)

    if model.model_kind == "ANOMALY_DETECTION":
        y_true = np.asarray([int(r["is_anomaly"]) for r in split.test], dtype=int)
        scores = loaded.anomaly_scores(X_test)
        metrics_payload = anomaly_metrics(y_true, loaded.predict_anomaly(X_test), scores, k=300)
    else:
        y_true = np.asarray([int(r["is_fraud"]) for r in split.test], dtype=int)
        probabilities = loaded.predict_proba(X_test)
        predictions = (probabilities >= 0.5).astype(int)
        metrics_payload = classification_metrics(y_true, predictions, probabilities)

    evaluation = registry.record_evaluation(
        version_id=serving.id,
        metrics=metrics_payload,
        split="test",
        sample_count=len(X_test),
        notes="On-demand re-evaluation on a fresh deterministic split.",
    )
    session.commit()
    return {
        "model_code": model.code,
        "version": serving.version,
        "evaluation_id": str(evaluation.id),
        "metrics": metrics_payload,
        "sample_count": len(X_test),
        "disclaimer": "Evaluated on synthetic data generated with a fixed seed.",
    }


@router.get(
    "/model-drift",
    response_model=list[DriftResponse],
    summary="Recent drift events",
)
def list_drift(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("risk:read")],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[DriftResponse]:
    from ledgercore.modules.intelligence.mlops.registry import ModelRegistryService

    rows = ModelRegistryService(session, settings).recent_drift(limit=limit)
    return [DriftResponse.model_validate(r) for r in rows]


@router.post(
    "/models/train",
    response_model=TrainResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Train and register the fraud models",
    description=(
        "Generates a deterministic synthetic dataset, trains both models, evaluates "
        "them on a leak-free held-out split, and runs them through the governance "
        "gates. Activation requires an explicitly approved, validated version and "
        "is off unless requested."
    ),
)
def train_models(
    payload: TrainRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("admin:manage")],
) -> TrainResponse:
    _require_ai(settings)
    from ledgercore.modules.intelligence.training.orchestrator import TrainingOrchestrator

    outcome = TrainingOrchestrator(session, settings).run(
        seed=payload.seed,
        n_entities=payload.n_entities,
        days=payload.days,
        activate=payload.activate,
        triggered_by=principal.user.id,  # type: ignore[attr-defined]
    )
    session.commit()
    return TrainResponse(**outcome.as_dict())


@router.get(
    "/health",
    response_model=dict,
    summary="Intelligence layer health",
    description=(
        "Reports which components are enabled and available. The financial core "
        "works regardless of what this endpoint reports."
    ),
)
def ai_health(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("report:read")],
) -> dict:
    from ledgercore.modules.intelligence.copilot.llm import build_provider
    from ledgercore.modules.intelligence.copilot.tools import TOOL_SPECS
    from ledgercore.modules.intelligence.features.engineering import FEATURE_VERSION
    from ledgercore.modules.intelligence.mlops.registry import MlflowTracker
    from ledgercore.modules.intelligence.models import AIModel, AIModelVersion

    serving = session.execute(
        select(AIModel.code, AIModelVersion.version, AIModelVersion.algorithm)
        .join(AIModelVersion, AIModelVersion.model_id == AIModel.id)
        .where(AIModelVersion.is_serving.is_(True))
    ).all()

    llm = build_provider(settings)
    limitations: list[str] = []
    if not settings.ai_enabled:
        limitations.append("AI layer disabled (ai_enabled=false).")
    if not serving:
        limitations.append("No serving model; scoring falls back to rules only.")
    if llm.name == "none":
        limitations.append(
            "No LLM provider configured; the copilot answers deterministically from tools."
        )
    if not settings.ai_mlflow_enabled:
        limitations.append("MLflow tracking disabled; artefacts are stored on disk only.")

    return {
        "enabled": settings.ai_enabled,
        "copilot_enabled": settings.ai_copilot_enabled,
        "worker_enabled": settings.ai_worker_enabled,
        "serving_models": [
            {"code": code, "version": version, "algorithm": algorithm}
            for code, version, algorithm in serving
        ],
        "mlflow": MlflowTracker(settings).status().as_dict(),
        "llm_provider": llm.name,
        "llm_available": llm.is_available(),
        "feature_version": FEATURE_VERSION,
        "tools": [spec.name for spec in TOOL_SPECS],
        "limitations": limitations,
    }


@router.get(
    "/metrics",
    summary="AI metrics reference",
    description="Documents the AI metric families exposed on /metrics.",
)
def ai_metrics_reference(settings: SettingsDep) -> dict:
    return {
        "families": [
            "ledgercore_ai_inference_total",
            "ledgercore_ai_inference_duration_seconds",
            "ledgercore_ai_inference_errors_total",
            "ledgercore_ai_model_predictions_total",
            "ledgercore_ai_model_version_active",
            "ledgercore_ai_alerts_generated_total",
            "ledgercore_ai_reconciliation_candidates_total",
            "ledgercore_ai_copilot_requests_total",
            "ledgercore_ai_copilot_tool_calls_total",
            "ledgercore_ai_model_drift_events_total",
            "ledgercore_ai_worker_queue_depth",
        ],
        "labels": "Only bounded labels (model, category, tool, kind). Never IDs or amounts.",
    }


# ------------------------------------------------------------- governance
@router.get(
    "/approvals",
    response_model=PageResponse[dict],
    summary="List four-eyes approval requests",
    description=(
        "Approvals cover sensitive AI decisions only: model activation and alert "
        "disposition. An approval can never authorise a financial action."
    ),
)
def list_approvals(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("admin:manage")],
    pagination: Annotated[PaginationParams, Depends()],
    approval_status: Annotated[str | None, Query(alias="status")] = None,
    action: Annotated[str | None, Query()] = None,
) -> PageResponse[dict]:
    from ledgercore.modules.intelligence.approvals import ApprovalService

    rows, total = ApprovalService(session, settings).list(
        organization_id,
        status=approval_status,
        action=action,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return PageResponse[dict](
        items=[_approval_payload(row) for row in rows],
        meta=page_meta(total, pagination.page, pagination.page_size),
    )


@router.post(
    "/approvals",
    response_model=dict,
    status_code=status.HTTP_201_CREATED,
    summary="Request approval for a sensitive AI action",
    description=(
        "The requester cannot approve their own request. A distinct principal "
        "must approve it before the action is executed."
    ),
)
def request_approval(
    payload: dict,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("admin:manage")],
) -> dict:
    if not settings.ai_approvals_enabled:
        raise ValidationError(
            "the approval workflow is disabled; set ai_approvals_enabled=true",
            code="approvals_disabled",
        )
    from ledgercore.modules.intelligence.approvals import ApprovalAction, ApprovalService

    try:
        action = ApprovalAction(str(payload.get("action", "")).upper())
        resource_id = uuid.UUID(str(payload.get("resource_id")))
    except (ValueError, TypeError) as exc:
        raise ValidationError(
            "action and a valid resource_id are required", code="approval_invalid_payload"
        ) from exc

    record = ApprovalService(session, settings).request(
        organization_id=organization_id,
        action=action,
        resource_type=str(payload.get("resource_type", "")),
        resource_id=resource_id,
        requested_by=principal.user.id,  # type: ignore[attr-defined]
        justification=str(payload.get("justification", "")),
    )
    session.commit()
    return _approval_payload(record)


@router.get(
    "/approvals/{request_id}",
    response_model=dict,
    summary="Get one approval request",
)
def get_approval(
    request_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("admin:manage")],
) -> dict:
    from ledgercore.modules.intelligence.approvals import ApprovalService

    record = ApprovalService(session, settings).get(organization_id, request_id)
    return _approval_payload(record)


@router.post(
    "/approvals/{request_id}/approve",
    response_model=dict,
    summary="Approve a request (must be a different principal)",
    description=(
        "Self-approval is rejected by the service and by a database constraint. "
        "Approving executes the *AI* action only: no journal, balance or payment "
        "is touched."
    ),
)
def approve_request(
    request_id: uuid.UUID,
    payload: dict,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("admin:manage")],
) -> dict:
    from ledgercore.modules.intelligence.approvals import ApprovalService

    outcome = ApprovalService(session, settings).approve(
        organization_id=organization_id,
        request_id=request_id,
        approved_by=principal.user.id,  # type: ignore[attr-defined]
        note=str(payload.get("note", "")),
        execute=bool(payload.get("execute", True)),
    )
    session.commit()
    return outcome.as_dict()


@router.post(
    "/approvals/{request_id}/reject",
    response_model=dict,
    summary="Reject a request",
)
def reject_request(
    request_id: uuid.UUID,
    payload: dict,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("admin:manage")],
) -> dict:
    from ledgercore.modules.intelligence.approvals import ApprovalService

    outcome = ApprovalService(session, settings).reject(
        organization_id=organization_id,
        request_id=request_id,
        rejected_by=principal.user.id,  # type: ignore[attr-defined]
        note=str(payload.get("note", "")),
    )
    session.commit()
    return outcome.as_dict()


def _approval_payload(row) -> dict:
    return {
        "id": str(row.id),
        "action": row.action,
        "resource_type": row.resource_type,
        "resource_id": str(row.resource_id),
        "status": row.status,
        "requested_by": str(row.requested_by),
        "approved_by": str(row.approved_by) if row.approved_by else None,
        "justification": row.justification,
        "decision_note": row.decision_note,
        "requested_at": row.requested_at.isoformat(),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
    }


@router.get(
    "/retention/status",
    response_model=dict,
    summary="Retention policy status",
    description=(
        "Reports row counts, the age of the oldest row and how many rows are "
        "currently expired, per AI table. Financial tables are not part of the "
        "policy and never appear here."
    ),
)
def retention_status(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("admin:manage")],
) -> dict:
    from ledgercore.modules.intelligence.maintenance import RetentionService

    return RetentionService(session, settings).status()


@router.post(
    "/retention/dry-run",
    response_model=dict,
    summary="Preview what retention would delete",
    description="Deletes nothing. This is the safe default for inspecting the policy.",
)
def retention_dry_run(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("admin:manage")],
) -> dict:
    from ledgercore.modules.intelligence.maintenance import RetentionService

    return RetentionService(session, settings).dry_run().as_dict()


@router.post(
    "/retention/apply",
    response_model=dict,
    summary="Apply retention (deletes only ai_* rows)",
    description=(
        "Requires ai_retention_enabled=true. Deletes at most "
        "ai_retention_batch_size rows per table, never touching financial tables."
    ),
)
def retention_apply(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("admin:manage")],
) -> dict:
    from ledgercore.modules.intelligence.maintenance import RetentionService

    if not settings.ai_retention_enabled:
        raise ValidationError(
            "retention is disabled; set ai_retention_enabled=true to enable it",
            code="retention_disabled",
        )
    return RetentionService(session, settings).apply().as_dict()


__all__ = ["router"]
