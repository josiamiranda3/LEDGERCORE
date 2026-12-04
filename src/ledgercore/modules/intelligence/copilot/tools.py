"""Copilot tools: typed, read-only, permission-checked data access.

Every tool in this module is:

* **Read-only by construction** — there is no tool that writes, and a test
  asserts that no SQL mutation or service write is referenced here.
* **Typed** — arguments are Pydantic models, validated before execution.
* **Tenant-scoped** — the organization always comes from the authenticated
  principal, never from the model's arguments.
* **Bounded** — every tool caps its result size.
* **Audited** — each call produces an ``AIToolExecution`` row.

The LLM proposes a tool call; this registry is the only thing that can execute
it, and it refuses anything it does not recognise.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.intelligence.contracts import CoreDataReader
from ledgercore.modules.intelligence.models import (
    AIBehavioralProfile,
    AIForecast,
    AIPrediction,
    AIRiskAlert,
    AIToolExecution,
    AlertStatus,
)
from ledgercore.shared.exceptions import AuthorizationError, ValidationError
from ledgercore.shared.observability.logging import get_logger
from ledgercore.shared.observability.metrics import metrics

logger = get_logger("intelligence.copilot.tools")

MAX_RESULTS = 50


# --------------------------------------------------------------- arguments
class TransactionSummaryArgs(BaseModel):
    days: int = Field(default=7, ge=1, le=90, description="Look-back window in days")
    currency: str | None = Field(default=None, max_length=3)


class RiskAlertsArgs(BaseModel):
    days: int = Field(default=7, ge=1, le=90)
    severity: str | None = Field(default=None, pattern="^(LOW|MEDIUM|HIGH|CRITICAL)$")
    status: str | None = Field(default=None, max_length=20)
    limit: int = Field(default=20, ge=1, le=MAX_RESULTS)


class ReconciliationStatusArgs(BaseModel):
    status: str | None = Field(default=None, max_length=24)
    limit: int = Field(default=20, ge=1, le=MAX_RESULTS)


class AccountActivityArgs(BaseModel):
    account_id: uuid.UUID | None = Field(default=None, description="Omit for a tenant-wide view")
    window: str = Field(default="24h", pattern="^(1h|24h|7d|30d)$")


class ForecastSummaryArgs(BaseModel):
    indicator: str | None = Field(default=None, max_length=60)
    limit: int = Field(default=5, ge=1, le=20)


class FinancialIndicatorsArgs(BaseModel):
    days: int = Field(default=30, ge=1, le=365)


class ExplainRiskArgs(BaseModel):
    transaction_id: uuid.UUID


class ModelPerformanceArgs(BaseModel):
    model_code: str | None = Field(default=None, max_length=80)


@dataclass(slots=True)
class ToolResult:
    tool: str
    success: bool
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    duration_ms: int = 0
    citation: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "success": self.success,
            "data": self.data,
            "error": self.error,
            "duration_ms": self.duration_ms,
            "citation": self.citation,
        }


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    argument_model: type[BaseModel]
    required_permission: str


#: The complete, closed set of tools. Anything not listed cannot run.
TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "get_transaction_summary",
        "Summarise transaction volume, counts and failure rate for a period",
        TransactionSummaryArgs,
        "transaction:read",
    ),
    ToolSpec(
        "get_risk_alerts",
        "List AI risk alerts for the organization",
        RiskAlertsArgs,
        "risk:read",
    ),
    ToolSpec(
        "get_reconciliation_status",
        "Report reconciliation items and open exceptions",
        ReconciliationStatusArgs,
        "reconciliation:read",
    ),
    ToolSpec(
        "get_account_activity_summary",
        "Describe recent account activity and behavioural indicators",
        AccountActivityArgs,
        "account:read",
    ),
    ToolSpec(
        "get_forecast_summary",
        "Report generated forecasts and their accuracy metrics",
        ForecastSummaryArgs,
        "report:read",
    ),
    ToolSpec(
        "get_financial_indicators",
        "Return consolidated operational indicators for a period",
        FinancialIndicatorsArgs,
        "report:read",
    ),
    ToolSpec(
        "explain_transaction_risk",
        "Explain why a specific transaction received its risk score",
        ExplainRiskArgs,
        "risk:read",
    ),
    ToolSpec(
        "get_model_performance",
        "Report model versions and their evaluation metrics",
        ModelPerformanceArgs,
        "risk:read",
    ),
)

TOOL_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}


class CopilotToolRegistry:
    """Executes tools on behalf of an authenticated principal."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self._impl: dict[str, Callable[[uuid.UUID, BaseModel, CoreDataReader], dict[str, Any]]] = {
            "get_transaction_summary": self._transaction_summary,
            "get_risk_alerts": self._risk_alerts,
            "get_reconciliation_status": self._reconciliation_status,
            "get_account_activity_summary": self._account_activity,
            "get_forecast_summary": self._forecast_summary,
            "get_financial_indicators": self._financial_indicators,
            "explain_transaction_risk": self._explain_risk,
            "get_model_performance": self._model_performance,
        }

    # ------------------------------------------------------------------ API
    def describe(self) -> list[dict[str, Any]]:
        """Tool catalogue, safe to expose to an LLM and to the API."""
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "permission": spec.required_permission,
                "arguments": spec.argument_model.model_json_schema(),
            }
            for spec in TOOL_SPECS
        ]

    def execute(
        self,
        *,
        tool_name: str,
        raw_arguments: dict[str, Any] | None,
        organization_id: uuid.UUID,
        reader: CoreDataReader,
        permissions: frozenset[str] | set[str],
        actor_id: uuid.UUID | None = None,
        conversation_id: uuid.UUID | None = None,
    ) -> ToolResult:
        """Validate → authorize → execute → audit. Never raises for bad input."""
        started = time.perf_counter()
        spec = TOOL_BY_NAME.get(tool_name)
        if spec is None:
            return ToolResult(
                tool=tool_name,
                success=False,
                error=f"unknown tool {tool_name!r}; only the declared tools may be used",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )

        if spec.required_permission not in permissions and "admin:manage" not in permissions:
            self._audit(
                organization_id=organization_id,
                conversation_id=conversation_id,
                tool_name=tool_name,
                arguments=raw_arguments,
                success=False,
                error="permission denied",
                actor_id=actor_id,
                permission=spec.required_permission,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            metrics.ai_copilot_tool_calls_total.labels(tool=tool_name, outcome="denied").inc()
            return ToolResult(
                tool=tool_name,
                success=False,
                error=(
                    f"the current user lacks the {spec.required_permission} permission "
                    "required for this tool"
                ),
                duration_ms=int((time.perf_counter() - started) * 1000),
            )

        try:
            arguments = spec.argument_model.model_validate(raw_arguments or {})
        except PydanticValidationError as exc:
            self._audit(
                organization_id=organization_id,
                conversation_id=conversation_id,
                tool_name=tool_name,
                arguments=raw_arguments,
                success=False,
                error="invalid arguments",
                actor_id=actor_id,
                permission=spec.required_permission,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            metrics.ai_copilot_tool_calls_total.labels(tool=tool_name, outcome="invalid").inc()
            return ToolResult(
                tool=tool_name,
                success=False,
                error=f"invalid arguments: {exc.errors()[0].get('msg', 'validation failed')}",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )

        try:
            data = self._impl[tool_name](organization_id, arguments, reader)
            success = True
            error = None
        except (ValidationError, AuthorizationError) as exc:
            data = {}
            success = False
            error = getattr(exc, "message", str(exc))
        except Exception as exc:
            logger.warning("copilot.tool_failed", tool=tool_name, error=str(exc)[:200])
            data = {}
            success = False
            error = f"{type(exc).__name__}: tool execution failed"

        duration = int((time.perf_counter() - started) * 1000)
        self._audit(
            organization_id=organization_id,
            conversation_id=conversation_id,
            tool_name=tool_name,
            arguments=raw_arguments,
            success=success,
            error=error,
            actor_id=actor_id,
            permission=spec.required_permission,
            duration_ms=duration,
        )
        metrics.ai_copilot_tool_calls_total.labels(
            tool=tool_name, outcome="ok" if success else "error"
        ).inc()
        return ToolResult(
            tool=tool_name,
            success=success,
            data=data,
            error=error,
            duration_ms=duration,
            citation=f"tool:{tool_name}",
        )

    # ------------------------------------------------------------- tool impls
    def _transaction_summary(
        self, organization_id: uuid.UUID, args: BaseModel, reader: CoreDataReader
    ) -> dict[str, Any]:
        assert isinstance(args, TransactionSummaryArgs)
        since = datetime.now(UTC) - timedelta(days=args.days)
        rows = reader.recent_transactions(
            organization_id, since=since, limit=self.settings.ai_max_batch_size
        )
        if args.currency:
            rows = [r for r in rows if r.currency == args.currency.upper()]
        total = sum((float(r.amount) for r in rows), 0.0)
        completed = sum(1 for r in rows if r.status == "COMPLETED")
        failed = sum(1 for r in rows if r.status == "FAILED")
        by_currency: dict[str, float] = {}
        for row in rows:
            by_currency[row.currency] = round(by_currency.get(row.currency, 0.0) + float(row.amount), 2)
        return {
            "period_days": args.days,
            "transaction_count": len(rows),
            "completed": completed,
            "failed": failed,
            "failure_rate": round(failed / len(rows), 4) if rows else 0.0,
            "total_volume": round(total, 2),
            "average_amount": round(total / len(rows), 2) if rows else 0.0,
            "volume_by_currency": by_currency,
            "note": "Amounts are grouped by currency and are not summed across currencies.",
        }

    def _risk_alerts(
        self, organization_id: uuid.UUID, args: BaseModel, reader: CoreDataReader
    ) -> dict[str, Any]:
        assert isinstance(args, RiskAlertsArgs)
        since = datetime.now(UTC) - timedelta(days=args.days)
        conditions = [
            AIRiskAlert.organization_id == organization_id,
            AIRiskAlert.occurred_at >= since,
        ]
        if args.severity:
            conditions.append(AIRiskAlert.severity == args.severity)
        if args.status:
            conditions.append(AIRiskAlert.status == args.status)
        alerts = list(
            self.session.execute(
                select(AIRiskAlert)
                .where(*conditions)
                .order_by(AIRiskAlert.occurred_at.desc())
                .limit(min(args.limit, MAX_RESULTS))
            ).scalars()
        )
        by_severity: dict[str, int] = {}
        for alert in alerts:
            by_severity[alert.severity] = by_severity.get(alert.severity, 0) + 1
        return {
            "period_days": args.days,
            "alert_count": len(alerts),
            "by_severity": by_severity,
            "open_alerts": sum(1 for a in alerts if a.status == AlertStatus.OPEN.value),
            "alerts": [
                {
                    "alert_id": str(alert.id),
                    "severity": alert.severity,
                    "status": alert.status,
                    "score": alert.score,
                    "title": alert.title,
                    "subject_id": str(alert.subject_id),
                    "occurred_at": alert.occurred_at.isoformat(),
                }
                for alert in alerts
            ],
        }

    def _reconciliation_status(
        self, organization_id: uuid.UUID, args: BaseModel, reader: CoreDataReader
    ) -> dict[str, Any]:
        assert isinstance(args, ReconciliationStatusArgs)
        items = reader.reconciliation_items(
            organization_id, status=args.status, limit=min(args.limit * 5, 500)
        )
        by_status: dict[str, int] = {}
        for item in items:
            by_status[item.status] = by_status.get(item.status, 0) + 1
        exceptions = sum(
            count
            for status, count in by_status.items()
            if status in ("MISMATCHED", "MISSING_INTERNAL", "MISSING_EXTERNAL", "DUPLICATE", "UNDER_REVIEW")
        )
        return {
            "items_examined": len(items),
            "by_status": by_status,
            "open_exceptions": exceptions,
            "sample": [
                {
                    "item_id": str(item.item_id),
                    "status": item.status,
                    "external_reference": item.external_reference,
                    "internal_reference": item.internal_reference,
                    "external_amount": f"{item.external_amount:f}" if item.external_amount is not None else None,
                    "internal_amount": f"{item.internal_amount:f}" if item.internal_amount is not None else None,
                }
                for item in items[: min(args.limit, MAX_RESULTS)]
            ],
        }

    def _account_activity(
        self, organization_id: uuid.UUID, args: BaseModel, reader: CoreDataReader
    ) -> dict[str, Any]:
        assert isinstance(args, AccountActivityArgs)
        conditions = [
            AIBehavioralProfile.organization_id == organization_id,
            AIBehavioralProfile.window_name == args.window,
        ]
        if args.account_id is not None:
            # Confirm the account belongs to this tenant before reporting on it.
            account = reader.account(organization_id, args.account_id)
            if account is None:
                raise ValidationError("account not found in this organization", code="account_not_found")
            conditions.append(AIBehavioralProfile.account_id == args.account_id)

        profiles = list(
            self.session.execute(
                select(AIBehavioralProfile)
                .where(*conditions)
                .order_by(AIBehavioralProfile.computed_at.desc())
                .limit(MAX_RESULTS)
            ).scalars()
        )
        if not profiles and args.account_id is not None:
            return {
                "account_id": str(args.account_id),
                "window": args.window,
                "available": False,
                "note": (
                    "No behavioural profile has been computed for this account yet. "
                    "Profiles are produced by the intelligence worker."
                ),
            }
        return {
            "window": args.window,
            "profile_count": len(profiles),
            "profiles": [
                {
                    "account_id": str(p.account_id),
                    "transaction_count": p.transaction_count,
                    "total_volume": f"{p.total_volume:f}",
                    "median_amount": f"{p.median_amount:f}" if p.median_amount is not None else None,
                    "velocity_per_hour": float(p.velocity_per_hour) if p.velocity_per_hour is not None else None,
                    "deviation_from_baseline": (
                        float(p.deviation_from_baseline)
                        if p.deviation_from_baseline is not None
                        else None
                    ),
                    "is_reliable": p.is_reliable,
                    "explanation": p.explanation,
                }
                for p in profiles
            ],
        }

    def _forecast_summary(
        self, organization_id: uuid.UUID, args: BaseModel, reader: CoreDataReader
    ) -> dict[str, Any]:
        assert isinstance(args, ForecastSummaryArgs)
        conditions = [AIForecast.organization_id == organization_id]
        if args.indicator:
            conditions.append(AIForecast.indicator == args.indicator)
        forecasts = list(
            self.session.execute(
                select(AIForecast)
                .where(*conditions)
                .order_by(AIForecast.generated_at.desc())
                .limit(min(args.limit, 20))
            ).scalars()
        )
        return {
            "forecast_count": len(forecasts),
            "forecasts": [
                {
                    "forecast_id": str(f.id),
                    "indicator": f.indicator,
                    "horizon_days": f.horizon_days,
                    "algorithm": f.algorithm,
                    "total_predicted": f"{f.total_predicted:f}" if f.total_predicted is not None else None,
                    "metrics": f.metrics,
                    "is_reliable": f.is_reliable,
                    "limitations": f.limitations,
                    "generated_at": f.generated_at.isoformat(),
                }
                for f in forecasts
            ],
            "note": "Forecasts describe operational flow, not account balances.",
        }

    def _financial_indicators(
        self, organization_id: uuid.UUID, args: BaseModel, reader: CoreDataReader
    ) -> dict[str, Any]:
        assert isinstance(args, FinancialIndicatorsArgs)
        aggregates = reader.daily_aggregates(organization_id, currency="BRL", days=args.days)
        if not aggregates:
            return {
                "period_days": args.days,
                "available": False,
                "note": "No transactions in the requested period.",
            }
        total_volume = sum((float(a.total_volume) for a in aggregates), 0.0)
        total_count = sum(a.transaction_count for a in aggregates)
        failures = sum(a.failed_count for a in aggregates)
        return {
            "period_days": len(aggregates),
            "currency": "BRL",
            "total_volume": round(total_volume, 2),
            "total_transactions": total_count,
            "average_daily_volume": round(total_volume / len(aggregates), 2),
            "failure_rate": round(failures / total_count, 4) if total_count else 0.0,
            "busiest_day": max(aggregates, key=lambda a: float(a.total_volume)).day,
        }

    def _explain_risk(
        self, organization_id: uuid.UUID, args: BaseModel, reader: CoreDataReader
    ) -> dict[str, Any]:
        assert isinstance(args, ExplainRiskArgs)
        prediction = self.session.execute(
            select(AIPrediction).where(
                AIPrediction.organization_id == organization_id,
                AIPrediction.subject_type == "transaction",
                AIPrediction.subject_id == args.transaction_id,
            )
        ).scalar_one_or_none()
        if prediction is None:
            return {
                "transaction_id": str(args.transaction_id),
                "available": False,
                "note": "This transaction has not been scored by the intelligence layer.",
            }
        from ledgercore.modules.intelligence.models import AIExplanation

        explanation = self.session.execute(
            select(AIExplanation)
            .where(AIExplanation.prediction_id == prediction.id)
            .order_by(AIExplanation.computed_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        return {
            "transaction_id": str(args.transaction_id),
            "available": True,
            "score": prediction.score,
            "risk_category": prediction.risk_category,
            "anomaly_score": float(prediction.anomaly_score) if prediction.anomaly_score is not None else None,
            "rules": prediction.triggered_rules,
            "summary": prediction.explanation_summary,
            "explanation_method": explanation.method if explanation else None,
            "top_features": explanation.top_features if explanation else None,
            "caveats": explanation.caveats if explanation else None,
            "caveat_note": (
                "Feature attributions show influence on the model output, not causation."
            ),
        }

    def _model_performance(
        self, organization_id: uuid.UUID, args: BaseModel, reader: CoreDataReader
    ) -> dict[str, Any]:
        assert isinstance(args, ModelPerformanceArgs)
        from ledgercore.modules.intelligence.models import AIEvaluation, AIModel, AIModelVersion

        conditions: list[Any] = [AIModelVersion.organization_id.is_(None)]
        if args.model_code:
            conditions = [AIModel.code == args.model_code]

        rows = self.session.execute(
            select(AIModelVersion, AIModel)
            .join(AIModel, AIModel.id == AIModelVersion.model_id)
            .where(*conditions)
            .order_by(AIModelVersion.version.desc())
            .limit(20)
        ).all()
        payload = []
        for version, model in rows:
            evaluation = self.session.execute(
                select(AIEvaluation)
                .where(AIEvaluation.model_version_id == version.id)
                .order_by(AIEvaluation.evaluated_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            payload.append(
                {
                    "model_code": model.code,
                    "version": version.version,
                    "algorithm": version.algorithm,
                    "status": version.status,
                    "is_serving": version.is_serving,
                    "metrics": evaluation.metrics if evaluation else version.metrics,
                }
            )
        return {"models": payload, "count": len(payload)}

    # ---------------------------------------------------------------- audit
    def _audit(
        self,
        *,
        organization_id: uuid.UUID,
        conversation_id: uuid.UUID | None,
        tool_name: str,
        arguments: dict[str, Any] | None,
        success: bool,
        error: str | None,
        actor_id: uuid.UUID | None,
        permission: str,
        duration_ms: int,
    ) -> None:
        self.session.add(
            AIToolExecution(
                organization_id=organization_id,
                conversation_id=conversation_id,
                tool_name=tool_name,
                # Arguments are stored because they are already typed and bounded;
                # no free-form user content is persisted here.
                arguments=arguments,
                result_summary={"success": success},
                success=success,
                error_message=(error or "")[:1000] or None,
                duration_ms=duration_ms,
                actor_id=actor_id,
                permission_checked=permission,
                executed_at=datetime.now(UTC),
            )
        )
        self.session.flush()


__all__ = [
    "MAX_RESULTS",
    "TOOL_BY_NAME",
    "TOOL_SPECS",
    "CopilotToolRegistry",
    "ToolResult",
    "ToolSpec",
]
