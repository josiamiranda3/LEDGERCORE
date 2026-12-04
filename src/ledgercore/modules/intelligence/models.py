"""Persistence models for the Financial Intelligence layer.

Design rules:

* Every table carries ``organization_id`` (tenant isolation is not optional).
* No foreign key points *into* core tables from a place where a cascade could
  delete core history. References are by value where decoupling matters more
  than referential integrity (predictions must survive a transaction being
  archived).
* Identifiers follow the project convention: UUID generated in Python.
* All instants are timezone-aware UTC.
* Payloads are JSONB with explicit schemas validated by Pydantic at the
  application boundary.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

# Import the referenced core tables so this module's foreign keys resolve even
# when it is imported standalone (e.g. a training script). Harmless when the
# full registry was already imported: SQLAlchemy models are idempotent.
import ledgercore.modules.organizations.models  # noqa: F401
from ledgercore.shared.database.base import (
    JSONType,
    TimestampMixin,
    TZDateTime,
    UUIDPrimaryKeyMixin,
)
from ledgercore.shared.database.orm import Base
from ledgercore.shared.domain import StrEnum


# --------------------------------------------------------------------- enums
class ModelStatus(StrEnum):
    DEVELOPMENT = "DEVELOPMENT"
    VALIDATED = "VALIDATED"
    APPROVED = "APPROVED"
    ACTIVE = "ACTIVE"
    DEPRECATED = "DEPRECATED"
    ARCHIVED = "ARCHIVED"

    @classmethod
    def activatable(cls) -> tuple[str, ...]:
        """Only an APPROVED or already-ACTIVE model may serve traffic."""
        return (cls.APPROVED.value, cls.ACTIVE.value)


class ModelKind(StrEnum):
    ANOMALY_DETECTION = "ANOMALY_DETECTION"
    RISK_CLASSIFICATION = "RISK_CLASSIFICATION"
    RECONCILIATION_MATCHER = "RECONCILIATION_MATCHER"
    FORECASTING = "FORECASTING"


class RiskCategory(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @classmethod
    def ordered(cls) -> list[str]:
        return [cls.LOW.value, cls.MEDIUM.value, cls.HIGH.value, cls.CRITICAL.value]


class EvaluationStatus(StrEnum):
    COMPLETED = "COMPLETED"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class AlertStatus(StrEnum):
    OPEN = "OPEN"
    IN_REVIEW = "IN_REVIEW"
    CONFIRMED = "CONFIRMED"
    FALSE_POSITIVE = "FALSE_POSITIVE"
    DISMISSED = "DISMISSED"
    ESCALATED = "ESCALATED"

    @classmethod
    def terminal(cls) -> tuple[str, ...]:
        return (cls.CONFIRMED.value, cls.FALSE_POSITIVE.value, cls.DISMISSED.value)


class CandidateConfidence(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    NO_MATCH = "NO_MATCH"


class CandidateStatus(StrEnum):
    SUGGESTED = "SUGGESTED"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class DriftKind(StrEnum):
    DATA = "DATA"
    FEATURE = "FEATURE"
    PREDICTION = "PREDICTION"
    PERFORMANCE = "PERFORMANCE"


class ApprovalStatus(StrEnum):
    """Lifecycle of a four-eyes approval request."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


class ConversationStatus(StrEnum):
    ACTIVE = "ACTIVE"
    ARCHIVED = "ARCHIVED"


# ------------------------------------------------------------- model registry
class AIModel(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Stable identity of a model family (e.g. ``fraud-risk-classifier``)."""

    __tablename__ = "ai_models"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    code: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(String(600), nullable=True)
    model_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    task: Mapped[str] = mapped_column(String(40), nullable=False, default="classification")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)

    versions: Mapped[list[AIModelVersion]] = relationship(
        back_populates="model", cascade="all, delete-orphan", passive_deletes=True,
        order_by="AIModelVersion.version",
    )

    __table_args__ = (
        UniqueConstraint("organization_id", "code", name="uq_ai_model_org_code"),
        CheckConstraint(
            "model_kind IN ('ANOMALY_DETECTION','RISK_CLASSIFICATION',"
            "'RECONCILIATION_MATCHER','FORECASTING')",
            name="ai_model_kind_valid",
        ),
    )


class AIModelVersion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One immutable trained artefact with its governance state."""

    __tablename__ = "ai_model_versions"

    model_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_models.id", ondelete="CASCADE"), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    algorithm: Mapped[str] = mapped_column(String(60), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=ModelStatus.DEVELOPMENT.value)
    is_serving: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    dataset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_dataset_versions.id", ondelete="SET NULL"), nullable=True
    )
    artifact_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    artifact_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    feature_names: Mapped[list | None] = mapped_column(JSONType, nullable=True)
    hyperparameters: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    metrics: Mapped[dict | None] = mapped_column(JSONType, nullable=True)

    trained_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    training_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    training_seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    library_versions: Mapped[dict | None] = mapped_column(JSONType, nullable=True)

    validated_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    deprecated_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    notes: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    model: Mapped[AIModel] = relationship(back_populates="versions")

    __table_args__ = (
        UniqueConstraint("model_id", "version", name="uq_ai_model_version"),
        CheckConstraint(
            "status IN ('DEVELOPMENT','VALIDATED','APPROVED','ACTIVE','DEPRECATED','ARCHIVED')",
            name="ai_model_version_status_valid",
        ),
        CheckConstraint("version >= 1", name="ai_model_version_positive"),
        # A serving model must be approved (or already active). This is the
        # database-level guarantee behind "models cannot auto-activate".
        CheckConstraint(
            "is_serving = false OR status IN ('APPROVED','ACTIVE')",
            name="ai_serving_requires_approval",
        ),
        Index("ix_ai_model_versions_serving", "model_id", "is_serving"),
    )


class AIDatasetVersion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A reproducible snapshot of a training/evaluation dataset."""

    __tablename__ = "ai_dataset_versions"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    version: Mapped[str] = mapped_column(String(40), nullable=False)
    generator: Mapped[str] = mapped_column(String(80), nullable=False)
    seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    feature_version: Mapped[str] = mapped_column(String(40), nullable=False, default="v1")
    schema_json: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    label_distribution: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    scenario_distribution: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notes: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    __table_args__ = (
        UniqueConstraint("name", "version", name="uq_ai_dataset_name_version"),
    )


class AITrainingRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One training execution, with everything needed to reproduce it."""

    __tablename__ = "ai_training_runs"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    model_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_models.id", ondelete="SET NULL"), nullable=True, index=True
    )
    model_version_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    dataset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_dataset_versions.id", ondelete="SET NULL"), nullable=True
    )
    algorithm: Mapped[str] = mapped_column(String(60), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="RUNNING")
    seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hyperparameters: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    metrics: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    duration_seconds: Mapped[Decimal | None] = mapped_column(Numeric(12, 3, asdecimal=True), nullable=True)
    row_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    feature_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mlflow_run_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('RUNNING','COMPLETED','FAILED','CANCELLED')", name="ai_training_status_valid"
        ),
    )


class AIEvaluation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Recorded evaluation of a model version on a dataset split."""

    __tablename__ = "ai_evaluations"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    model_version_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_model_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dataset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_dataset_versions.id", ondelete="SET NULL"), nullable=True
    )
    split: Mapped[str] = mapped_column(String(20), nullable=False, default="test")
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=EvaluationStatus.COMPLETED.value
    )
    metrics: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    baseline_metrics: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    confusion_matrix: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    sample_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evaluated_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    notes: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('COMPLETED','DEGRADED','FAILED','SKIPPED')", name="ai_evaluation_status_valid"
        ),
    )


# -------------------------------------------------------------- predictions
class AIPrediction(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A scored subject (transaction, payment, or arbitrary reference)."""

    __tablename__ = "ai_predictions"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    model_version_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_model_versions.id", ondelete="SET NULL"), nullable=True
    )
    model_code: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    model_version_number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    subject_type: Mapped[str] = mapped_column(String(40), nullable=False, default="transaction")
    subject_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)

    score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    anomaly_score: Mapped[Decimal | None] = mapped_column(Numeric(10, 6, asdecimal=True), nullable=True)
    risk_category: Mapped[str] = mapped_column(String(16), nullable=False, default=RiskCategory.LOW.value)
    is_anomaly: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    features: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    triggered_rules: Mapped[list | None] = mapped_column(JSONType, nullable=True)
    explanation_summary: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    evaluation_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=EvaluationStatus.COMPLETED.value
    )
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    inference_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    evaluated_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)

    __table_args__ = (
        CheckConstraint("score >= 0 AND score <= 100", name="ai_prediction_score_range"),
        CheckConstraint(
            "risk_category IN ('LOW','MEDIUM','HIGH','CRITICAL')", name="ai_prediction_category_valid"
        ),
        CheckConstraint(
            "evaluation_status IN ('COMPLETED','DEGRADED','FAILED','SKIPPED')",
            name="ai_prediction_status_valid",
        ),
        UniqueConstraint(
            "model_code", "subject_type", "subject_id", name="uq_ai_prediction_subject"
        ),
        Index("ix_ai_predictions_org_time", "organization_id", "evaluated_at"),
        Index("ix_ai_predictions_category", "organization_id", "risk_category"),
    )


class AIExplanation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """SHAP (or equivalent) contribution set for one prediction."""

    __tablename__ = "ai_explanations"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    prediction_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_predictions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    model_version_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    method: Mapped[str] = mapped_column(String(40), nullable=False, default="SHAP")
    base_value: Mapped[Decimal | None] = mapped_column(Numeric(16, 8, asdecimal=True), nullable=True)
    output_value: Mapped[Decimal | None] = mapped_column(Numeric(16, 8, asdecimal=True), nullable=True)
    contributions: Mapped[list] = mapped_column(JSONType, nullable=False)
    top_features: Mapped[list | None] = mapped_column(JSONType, nullable=True)
    narrative: Mapped[str | None] = mapped_column(String(4000), nullable=True)
    caveats: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    is_reliable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    computed_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)

    __table_args__ = (
        CheckConstraint("method IN ('SHAP','FEATURE_IMPORTANCE','RULES_ONLY','NONE')", name="ai_explanation_method_valid"),
    )


class AIRiskAlert(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An actionable alert produced by a deterministic policy over AI output."""

    __tablename__ = "ai_risk_alerts"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    prediction_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_predictions.id", ondelete="SET NULL"), nullable=True
    )
    subject_type: Mapped[str] = mapped_column(String(40), nullable=False, default="transaction")
    subject_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    account_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)

    severity: Mapped[str] = mapped_column(String(16), nullable=False, default=RiskCategory.MEDIUM.value)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=AlertStatus.OPEN.value, index=True)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    summary: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    policy_code: Mapped[str] = mapped_column(String(60), nullable=False, default="fraud.default")
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    review_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    resolution: Mapped[str | None] = mapped_column(String(40), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)

    __table_args__ = (
        CheckConstraint(
            "severity IN ('LOW','MEDIUM','HIGH','CRITICAL')", name="ai_alert_severity_valid"
        ),
        CheckConstraint(
            "status IN ('OPEN','IN_REVIEW','CONFIRMED','FALSE_POSITIVE','DISMISSED','ESCALATED')",
            name="ai_alert_status_valid",
        ),
        CheckConstraint("score >= 0 AND score <= 100", name="ai_alert_score_range"),
        Index("ix_ai_alerts_org_status_time", "organization_id", "status", "occurred_at"),
    )


# --------------------------------------------------------------- behavioural
class AIBehavioralProfile(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Windowed operational profile of an account (no personal inference)."""

    __tablename__ = "ai_behavioral_profiles"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    account_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    window_name: Mapped[str] = mapped_column("window_name", String(10), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)

    transaction_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_volume: Mapped[Decimal] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=False, default=Decimal(0))
    mean_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    median_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    stddev_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    p95_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    max_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    velocity_per_hour: Mapped[Decimal | None] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=True)

    indicators: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    deviation_from_baseline: Mapped[Decimal | None] = mapped_column(Numeric(10, 4, asdecimal=True), nullable=True)
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3, asdecimal=True), nullable=True)
    is_reliable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    explanation: Mapped[str | None] = mapped_column(String(2000), nullable=True)

    computed_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    window_start: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    window_end: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "organization_id", "account_id", "window_name", "window_end", name="uq_ai_profile_window"
        ),
        CheckConstraint("window_name IN ('1h','24h','7d','30d')", name="ai_profile_window_valid"),
        CheckConstraint("confidence IS NULL OR (confidence >= 0 AND confidence <= 1)", name="ai_profile_confidence_range"),
    )


# ------------------------------------------------------------ reconciliation
class AIReconciliationCandidate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A suggested pairing between an external record and an internal payment."""

    __tablename__ = "ai_reconciliation_candidates"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    item_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)

    external_reference: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    external_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    external_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    external_occurred_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    internal_reference: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    internal_payment_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    internal_amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    internal_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    internal_occurred_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    score: Mapped[Decimal] = mapped_column(Numeric(6, 4, asdecimal=True), nullable=False)
    confidence: Mapped[str] = mapped_column(
        String(16), nullable=False, default=CandidateConfidence.LOW.value
    )
    factors: Mapped[list | None] = mapped_column(JSONType, nullable=True)
    explanation: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    blocking_issues: Mapped[list | None] = mapped_column(JSONType, nullable=True)
    model_code: Mapped[str] = mapped_column(String(80), nullable=False, default="reconciliation.matcher")
    model_version_number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=CandidateStatus.SUGGESTED.value
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    review_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    __table_args__ = (
        CheckConstraint("score >= 0 AND score <= 1", name="ai_candidate_score_range"),
        CheckConstraint(
            "confidence IN ('HIGH','MEDIUM','LOW','NO_MATCH')", name="ai_candidate_confidence_valid"
        ),
        CheckConstraint(
            "status IN ('SUGGESTED','ACCEPTED','REJECTED','NEEDS_REVIEW')",
            name="ai_candidate_status_valid",
        ),
        # One suggestion per (external reference, internal payment) pair: a
        # suggestion must never be silently duplicated for the same pair.
        UniqueConstraint(
            "organization_id",
            "external_reference",
            "internal_payment_id",
            name="uq_ai_candidate_pair",
        ),
        Index("ix_ai_candidates_org_status", "organization_id", "status"),
    )


# ---------------------------------------------------------------- forecasting
class AIForecast(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A forecast for one indicator over one horizon."""

    __tablename__ = "ai_forecasts"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    indicator: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    granularity: Mapped[str] = mapped_column(String(10), nullable=False, default="day")
    horizon_days: Mapped[int] = mapped_column(Integer, nullable=False)
    model_code: Mapped[str] = mapped_column(String(80), nullable=False, default="forecast.ets")
    model_version_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    algorithm: Mapped[str] = mapped_column(String(60), nullable=False)

    points: Mapped[list] = mapped_column(JSONType, nullable=False)
    total_predicted: Mapped[Decimal | None] = mapped_column(Numeric(38, 12, asdecimal=True), nullable=True)
    confidence_level: Mapped[Decimal | None] = mapped_column(Numeric(4, 3, asdecimal=True), nullable=True)

    metrics: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    baseline_metrics: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    is_reliable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    limitations: Mapped[str | None] = mapped_column(String(2000), nullable=True)

    history_start: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    history_end: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    generated_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)

    __table_args__ = (
        CheckConstraint("horizon_days > 0 AND horizon_days <= 365", name="ai_forecast_horizon_range"),
        CheckConstraint("granularity IN ('hour','day','week','month')", name="ai_forecast_granularity_valid"),
    )


# --------------------------------------------------------------------- drift
class AIDriftEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A detected distribution shift that may invalidate a model."""

    __tablename__ = "ai_drift_events"

    organization_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    model_version_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_model_versions.id", ondelete="CASCADE"), nullable=True
    )
    drift_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    feature_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    statistic: Mapped[str] = mapped_column(String(40), nullable=False, default="PSI")
    value: Mapped[Decimal] = mapped_column(Numeric(12, 6, asdecimal=True), nullable=False)
    threshold: Mapped[Decimal] = mapped_column(Numeric(12, 6, asdecimal=True), nullable=False)
    is_significant: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="MEDIUM")
    details: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    detected_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)

    __table_args__ = (
        CheckConstraint(
            "drift_kind IN ('DATA','FEATURE','PREDICTION','PERFORMANCE')", name="ai_drift_kind_valid"
        ),
        CheckConstraint("severity IN ('LOW','MEDIUM','HIGH','CRITICAL')", name="ai_drift_severity_valid"),
    )


# ------------------------------------------------------------------- copilot
class AIConversation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A copilot conversation, scoped to one tenant and one user."""

    __tablename__ = "ai_conversations"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="New conversation")
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ConversationStatus.ACTIVE.value
    )
    provider: Mapped[str] = mapped_column(String(40), nullable=False, default="none")
    model_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    message_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_message_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)

    messages: Mapped[list[AIMessage]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan", passive_deletes=True,
        order_by="AIMessage.sequence",
    )

    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE','ARCHIVED')", name="ai_conversation_status_valid"),
        Index("ix_ai_conversations_org_user", "organization_id", "user_id"),
    )


class AIMessage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One turn in a conversation, with citations and tool usage."""

    __tablename__ = "ai_messages"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_conversations.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(String(20000), nullable=False)
    tool_calls: Mapped[list | None] = mapped_column(JSONType, nullable=True)
    citations: Mapped[list | None] = mapped_column(JSONType, nullable=True)
    provider: Mapped[str | None] = mapped_column(String(40), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    token_usage: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    guardrail_flags: Mapped[list | None] = mapped_column(JSONType, nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    conversation: Mapped[AIConversation] = relationship(back_populates="messages")

    __table_args__ = (
        UniqueConstraint("conversation_id", "sequence", name="uq_ai_message_sequence"),
        CheckConstraint("role IN ('user','assistant','system','tool')", name="ai_message_role_valid"),
        CheckConstraint("sequence > 0", name="ai_message_sequence_positive"),
    )


class AIToolExecution(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Audit record of every tool invocation made on a user's behalf."""

    __tablename__ = "ai_tool_executions"

    organization_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    message_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    tool_name: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    arguments: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    result_summary: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    permission_checked: Mapped[str | None] = mapped_column(String(80), nullable=True)
    executed_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)

    __table_args__ = (Index("ix_ai_tool_exec_org_time", "organization_id", "executed_at"),)


# ---------------------------------------------------------------- governance
class ApprovalRequest(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A four-eyes approval request for a sensitive AI decision.

    The requester and the approver must be different principals. That rule is
    enforced here by ``chk_approval_no_self_approval`` as well as in the service,
    so a direct SQL update cannot bypass it.
    """

    __tablename__ = "ai_approval_requests"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False, index=True
    )
    action: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    resource_type: Mapped[str] = mapped_column(String(60), nullable=False)
    resource_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="PENDING", index=True
    )
    requested_by: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False, index=True
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    justification: Mapped[str] = mapped_column(String(1000), nullable=False)
    decision_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    requested_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    expires_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','APPROVED','REJECTED','EXPIRED','CANCELLED')",
            name="ai_approval_status_valid",
        ),
        CheckConstraint(
            "approved_by IS NULL OR approved_by <> requested_by",
            name="chk_approval_no_self_approval",
        ),
        CheckConstraint(
            "decided_at IS NULL OR status <> 'PENDING'",
            name="chk_approval_decided_consistency",
        ),
        Index("ix_ai_approval_org_status", "organization_id", "status"),
        Index("ix_ai_approval_resource", "resource_type", "resource_id"),
    )
