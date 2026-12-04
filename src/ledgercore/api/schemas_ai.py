"""Pydantic schemas for the Financial Intelligence API."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, field_serializer, field_validator

from ledgercore.shared.schemas import APIModel


class _DecimalString(APIModel):
    """Serializes Decimal as a fixed-scale string, never a float."""

    @field_serializer("*", when_used="json")
    def _ser(self, value: Any) -> Any:  # pragma: no cover - generic helper
        if isinstance(value, Decimal):
            return f"{value:f}"
        return value


# ------------------------------------------------------------------- fraud
class FraudScoreRequest(BaseModel):
    transaction_id: uuid.UUID = Field(description="Transaction to score within the caller's tenant")
    explain: bool = Field(default=True, description="Compute a SHAP explanation when possible")
    create_alert: bool = Field(default=True, description="Create an alert for HIGH/CRITICAL results")


class RuleHitResponse(APIModel):
    code: str
    description: str
    weight: int
    severity: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class FeatureContributionResponse(APIModel):
    feature: str
    label: str
    value: float
    shap_value: float
    direction: str
    relative_weight: float


class ExplanationResponse(APIModel):
    method: str
    base_value: float | None = None
    output_value: float | None = None
    contributions: list[FeatureContributionResponse] = Field(default_factory=list)
    top_features: list[FeatureContributionResponse] = Field(default_factory=list)
    narrative: str = ""
    caveats: str = ""
    is_reliable: bool = True


class FraudScoreResponse(APIModel):
    prediction_id: uuid.UUID | None
    subject_type: str
    subject_id: uuid.UUID
    score: int
    risk_category: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    anomaly_score: float | None
    is_anomaly: bool
    rules: list[RuleHitResponse] = Field(default_factory=list)
    explanation: ExplanationResponse | None = None
    explanation_id: uuid.UUID | None = None
    alert_id: uuid.UUID | None = None
    model_code: str
    model_version: int | None = None
    evaluation_status: str
    error_message: str | None = None
    inference_ms: int
    narrative: str = ""
    disclaimer: str = (
        "Advisory output only. The risk score is not a fraud probability and never "
        "authorizes or blocks a transaction by itself."
    )


class AlertResponse(APIModel):
    id: uuid.UUID
    severity: str
    status: str
    title: str
    summary: str | None
    score: int
    subject_type: str
    subject_id: uuid.UUID
    account_id: uuid.UUID | None
    policy_code: str
    policy_version: int
    occurred_at: datetime
    reviewed_at: datetime | None = None
    review_note: str | None = None
    resolution: str | None = None


class AlertReviewRequest(BaseModel):
    status: Literal["CONFIRMED", "FALSE_POSITIVE", "DISMISSED", "IN_REVIEW", "ESCALATED"]
    note: str = Field(min_length=3, max_length=1000)


class PredictionResponse(APIModel):
    id: uuid.UUID
    model_code: str
    model_version: int | None
    subject_type: str
    subject_id: uuid.UUID
    score: int
    risk_category: str
    anomaly_score: Decimal | None
    is_anomaly: bool
    triggered_rules: list[dict[str, Any]] | None
    explanation_summary: str | None
    evaluation_status: str
    inference_ms: int | None
    evaluated_at: datetime

    @field_serializer("anomaly_score")
    def _ser_anomaly(self, value: Decimal | None) -> str | None:
        return f"{value:f}" if value is not None else None


# ---------------------------------------------------------- reconciliation
class ReconciliationSuggestRequest(BaseModel):
    run_id: uuid.UUID | None = Field(default=None, description="Restrict to one reconciliation run")
    limit: int = Field(default=25, ge=1, le=200)
    max_candidates_per_item: int = Field(default=3, ge=1, le=5)


class MatchFactorResponse(APIModel):
    name: str
    weight: float
    raw_score: float
    contribution: float
    detail: str


class CandidateResponse(APIModel):
    id: uuid.UUID | None = None
    external_reference: str | None
    internal_reference: str | None
    internal_payment_id: uuid.UUID | None
    score: Decimal
    confidence: str
    status: str
    factors: list[MatchFactorResponse] = Field(default_factory=list)
    explanation: str | None
    blocking_issues: list[str] | None
    reviewed_at: datetime | None = None
    review_note: str | None = None

    @field_serializer("score")
    def _ser_score(self, value: Decimal) -> str:
        return f"{value:f}"


class CandidateReviewRequest(BaseModel):
    accepted: bool
    note: str = Field(min_length=3, max_length=1000)


# -------------------------------------------------------------- behavioural
class WindowProfileResponse(APIModel):
    account_id: uuid.UUID
    window: str
    currency: str
    transaction_count: int
    total_volume: str
    mean_amount: str | None
    median_amount: str | None
    stddev_amount: str | None
    p95_amount: str | None
    max_amount: str | None
    velocity_per_hour: float
    indicators: dict[str, Any]
    deviation_from_baseline: float | None
    confidence: float
    is_reliable: bool
    explanation: str
    window_start: datetime | None
    window_end: datetime | None


class AccountBehaviorResponse(APIModel):
    account_id: uuid.UUID
    currency: str
    windows: list[WindowProfileResponse]
    disclaimer: str = (
        "Behavioural analysis describes operational patterns only. It makes no "
        "inference about the person behind the account."
    )


class AnomalySummaryResponse(APIModel):
    account_id: uuid.UUID
    window: str
    currency: str
    deviation: float
    transaction_count: int
    total_volume: str
    confidence: float
    explanation: str
    detected_at: datetime


# -------------------------------------------------------------- forecasting
class ForecastRequest(BaseModel):
    indicator: Literal[
        "transaction_volume", "transaction_count", "average_ticket", "failure_count"
    ] = "transaction_volume"
    currency: str = Field(default="BRL", min_length=3, max_length=3)
    horizon_days: int | None = Field(default=None, ge=1, le=365)
    history_days: int = Field(default=90, ge=21, le=365)

    @field_validator("currency")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.upper()


class ForecastPointResponse(APIModel):
    day: str
    value: float
    lower: float | None = None
    upper: float | None = None


class ForecastResponse(APIModel):
    forecast_id: uuid.UUID | None = None
    indicator: str
    currency: str | None
    horizon_days: int
    algorithm: str
    points: list[ForecastPointResponse]
    total_predicted: float
    metrics: dict[str, float] = Field(default_factory=dict)
    baseline_metrics: dict[str, float] = Field(default_factory=dict)
    is_reliable: bool
    limitations: str
    history_days: int
    disclaimer: str = (
        "Forecast of operational flow, not of account balances. Not a financial "
        "projection and not investment advice."
    )


# ------------------------------------------------------------------ copilot
class ConversationCreateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=200)


class ConversationResponse(APIModel):
    id: uuid.UUID
    title: str
    status: str
    provider: str
    model_name: str | None
    message_count: int
    created_at: datetime
    last_message_at: datetime | None


class MessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class MessageResponse(APIModel):
    id: uuid.UUID
    sequence: int
    role: str
    content: str
    tool_calls: list[dict[str, Any]] | None
    citations: list[dict[str, Any]] | None
    provider: str | None
    model_name: str | None
    latency_ms: int | None
    guardrail_flags: list[str] | None
    created_at: datetime


class ToolExecutionResponse(APIModel):
    id: uuid.UUID
    tool_name: str
    arguments: dict[str, Any] | None
    success: bool
    error_message: str | None
    duration_ms: int | None
    permission_checked: str | None
    executed_at: datetime


class CopilotAnswerResponse(APIModel):
    conversation_id: uuid.UUID
    message_id: uuid.UUID
    content: str
    provider: str
    model: str
    latency_ms: int
    citations: list[dict[str, Any]]
    tool_results: list[dict[str, Any]]
    guardrail_flags: list[str]
    total_tool_calls: int
    disclaimer: str


class ToolSpecResponse(APIModel):
    name: str
    description: str
    permission: str
    arguments: dict[str, Any]


# --------------------------------------------------------------- model mgmt
class ModelVersionResponse(APIModel):
    id: uuid.UUID
    version: int
    algorithm: str
    status: str
    is_serving: bool
    metrics: dict[str, Any] | None
    hyperparameters: dict[str, Any] | None
    training_rows: int | None
    training_seed: int | None
    trained_at: datetime | None
    validated_at: datetime | None
    approved_at: datetime | None
    activated_at: datetime | None
    artifact_path: str | None
    artifact_sha256: str | None
    notes: str | None


class ModelResponse(APIModel):
    id: uuid.UUID
    code: str
    name: str
    description: str | None
    model_kind: str
    task: str
    is_active: bool
    versions: list[ModelVersionResponse] = Field(default_factory=list)


class EvaluationResponse(APIModel):
    id: uuid.UUID
    model_version_id: uuid.UUID
    split: str
    status: str
    metrics: dict[str, Any] | None
    baseline_metrics: dict[str, Any] | None
    confusion_matrix: dict[str, Any] | None
    sample_count: int | None
    evaluated_at: datetime
    notes: str | None


class TrainRequest(BaseModel):
    seed: int | None = Field(default=None, ge=0, le=1_000_000)
    n_entities: int = Field(default=120, ge=20, le=500)
    days: int = Field(default=120, ge=30, le=365)
    activate: bool = False


class TrainResponse(APIModel):
    dataset_rows: int
    dataset_version_id: uuid.UUID
    seed: int
    split: dict[str, int]
    leakage_check: dict[str, Any]
    models: list[dict[str, Any]]
    activated: bool
    mlflow_run_id: str | None
    disclaimer: str


class DriftResponse(APIModel):
    id: uuid.UUID
    drift_kind: str
    feature_name: str | None
    statistic: str
    value: Decimal
    threshold: Decimal
    is_significant: bool
    severity: str
    detected_at: datetime

    @field_serializer("value", "threshold")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


# ----------------------------------------------------------------- system
class AIHealthResponse(APIModel):
    enabled: bool
    copilot_enabled: bool
    worker_enabled: bool
    serving_models: list[dict[str, Any]]
    mlflow: dict[str, Any]
    llm_provider: str
    llm_available: bool
    feature_version: str
    tools: list[str]
    limitations: list[str] = Field(default_factory=list)


# ------------------------------------------------------------------- risk
class RiskAssessmentAIDetail(APIModel):
    """Combined view: deterministic core risk + AI signal."""

    transaction_id: uuid.UUID
    ai_available: bool
    ai_score: int | None = None
    ai_category: str | None = None
    anomaly_score: float | None = None
    core_score: int | None = None
    core_level: str | None = None
    core_decision: str | None = None
    rules: list[dict[str, Any]] = Field(default_factory=list)
    explanation: ExplanationResponse | None = None
    note: str = (
        "The deterministic core risk engine remains the system of record for "
        "decisions. AI output is advisory."
    )
