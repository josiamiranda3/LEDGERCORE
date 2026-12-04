"""Fraud scoring service: rules → model → deterministic policy → persisted artefact.

Composition contract (ADR-011, ADR-020):

1. **Rules always run.** They are the interpretable floor and never depend on a
   model, a directory or a network.
2. **The model adds signal when available.** Its contribution is bounded and its
   absence degrades the score instead of failing the request.
3. **A deterministic policy maps score → category → action.** The policy lives
   in configuration, not in the model. It can route to review; it can never
   block money irreversibly.
4. **Everything is persisted** with model code, model version, feature summary,
   explanation and correlation id, so a decision can be reconstructed later.

A scoring failure is downgraded to a partial result with ``evaluation_status``
set accordingly — never to an exception that would break the caller.
"""

from __future__ import annotations

import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.intelligence.contracts import CoreDataReader, TransactionProjection
from ledgercore.modules.intelligence.explainability.shap_service import (
    Explanation,
    ShapExplainer,
    confidence_from_history,
    rules_narrative,
)
from ledgercore.modules.intelligence.features.engineering import (
    FEATURE_NAMES,
    FEATURE_VERSION,
    FeatureBuilder,
)
from ledgercore.modules.intelligence.fraud.rules import (
    RuleHit,
    RuleThresholds,
    evaluate_rules,
    rules_score,
)
from ledgercore.modules.intelligence.models import (
    AIExplanation,
    AIModelVersion,
    AIPrediction,
    AIRiskAlert,
    AlertStatus,
    EvaluationStatus,
    ModelStatus,
    RiskCategory,
)
from ledgercore.modules.intelligence.training.pipeline import (
    LoadedModel,
    category_from_score,
    load_model,
    score_to_int,
)
from ledgercore.shared.observability.logging import get_logger
from ledgercore.shared.observability.metrics import metrics

logger = get_logger("intelligence.fraud")

#: The model code used for the supervised risk classifier.
RISK_MODEL_CODE = "fraud.risk_classifier"
ANOMALY_MODEL_CODE = "fraud.anomaly_detector"

#: How much of the final score the model may contribute. Rules keep a floor so a
#: single model cannot dominate a decision.
RULE_WEIGHT = 0.55
MODEL_WEIGHT = 0.45


@dataclass(slots=True)
class ScoringOutcome:
    """The complete, persisted result of scoring one subject."""

    prediction_id: uuid.UUID | None
    subject_type: str
    subject_id: uuid.UUID
    score: int
    risk_category: str
    anomaly_score: float | None
    is_anomaly: bool
    rules: list[RuleHit] = field(default_factory=list)
    features: dict[str, float] = field(default_factory=dict)
    explanation: Explanation | None = None
    explanation_id: uuid.UUID | None = None
    alert_id: uuid.UUID | None = None
    model_code: str = RISK_MODEL_CODE
    model_version_number: int | None = None
    evaluation_status: str = EvaluationStatus.COMPLETED.value
    error_message: str | None = None
    inference_ms: int = 0
    narrative: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "prediction_id": str(self.prediction_id) if self.prediction_id else None,
            "subject_type": self.subject_type,
            "subject_id": str(self.subject_id),
            "score": self.score,
            "risk_category": self.risk_category,
            "anomaly_score": round(self.anomaly_score, 6) if self.anomaly_score is not None else None,
            "is_anomaly": self.is_anomaly,
            "rules": [hit.as_dict() for hit in self.rules],
            "explanation": self.explanation.as_dict() if self.explanation else None,
            "explanation_id": str(self.explanation_id) if self.explanation_id else None,
            "alert_id": str(self.alert_id) if self.alert_id else None,
            "model_code": self.model_code,
            "model_version": self.model_version_number,
            "evaluation_status": self.evaluation_status,
            "error_message": self.error_message,
            "inference_ms": self.inference_ms,
            "narrative": self.narrative,
        }


class FraudScoringService:
    """Scores transactions against rules + optional models, then persists."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ------------------------------------------------------------------ models
    def _serving_version(self, model_code: str) -> AIModelVersion | None:
        """Return the ACTIVE (or APPROVED) version, if any."""
        from ledgercore.modules.intelligence.models import AIModel

        return self.session.execute(
            select(AIModelVersion)
            .join(AIModel, AIModel.id == AIModelVersion.model_id)
            .where(
                AIModel.code == model_code,
                AIModelVersion.is_serving.is_(True),
                AIModelVersion.status.in_(ModelStatus.activatable()),
            )
        ).scalar_one_or_none()

    def _load_serving(self, model_code: str) -> tuple[LoadedModel | None, AIModelVersion | None]:
        version = self._serving_version(model_code)
        if version is None or not version.artifact_path:
            return None, version
        try:
            return load_model(version.artifact_path), version
        except Exception as exc:
            logger.warning(
                "intelligence.model_load_failed", model=model_code, error=str(exc)[:200]
            )
            return None, version

    # ------------------------------------------------------------------ scoring
    def score_transaction(
        self,
        *,
        organization_id: uuid.UUID,
        reader: CoreDataReader,
        transaction: TransactionProjection,
        persist: bool = True,
        correlation_id: str | None = None,
        explain: bool | None = None,
        create_alert: bool = True,
        thresholds: RuleThresholds | None = None,
        actor_id: uuid.UUID | None = None,
    ) -> ScoringOutcome:
        """Score a single transaction end to end."""
        started = time.perf_counter()
        outcome = ScoringOutcome(
            prediction_id=None,
            subject_type="transaction",
            subject_id=transaction.transaction_id,
            score=0,
            risk_category=RiskCategory.LOW.value,
            anomaly_score=None,
            is_anomaly=False,
        )

        # ---- 1. features (always available: derived from the transaction itself)
        vector = self._build_vector(organization_id, reader, transaction)
        features = vector.as_dict()
        outcome.features = features

        # ---- 2. deterministic rules (never unavailable)
        hits = evaluate_rules(features, thresholds=thresholds)
        outcome.rules = hits
        rule_part = rules_score(hits)

        # ---- 3. model signal (optional, bounded)
        model_part = 0.0
        anomaly_raw: float | None = None
        loaded, version = self._load_serving(RISK_MODEL_CODE)
        anomaly_model, _anomaly_version = self._load_serving(ANOMALY_MODEL_CODE)
        matrix = np.asarray([vector.to_float_list()], dtype=float)

        if loaded is not None:
            try:
                probability = float(loaded.predict_proba(matrix)[0])
                model_part = score_to_int(probability) * MODEL_WEIGHT
                outcome.model_version_number = version.version if version else None
            except Exception as exc:
                outcome.evaluation_status = EvaluationStatus.DEGRADED.value
                outcome.error_message = f"model inference failed: {type(exc).__name__}"
                logger.warning("intelligence.inference_failed", error=str(exc)[:200])
                metrics.ai_inference_errors_total.labels(model=RISK_MODEL_CODE).inc()
        else:
            # No serving model is not an error: rules remain authoritative.
            outcome.evaluation_status = EvaluationStatus.DEGRADED.value
            outcome.error_message = "no serving risk model; rules-only scoring"

        if anomaly_model is not None:
            try:
                scores = anomaly_model.anomaly_scores(matrix)
                anomaly_raw = float(scores[0])
                prediction = anomaly_model.predict_anomaly(matrix)[0]
                outcome.is_anomaly = bool(prediction == -1)
            except Exception as exc:
                logger.warning("intelligence.anomaly_failed", error=str(exc)[:200])
                metrics.ai_inference_errors_total.labels(model=ANOMALY_MODEL_CODE).inc()

        outcome.anomaly_score = anomaly_raw

        # ---- 4. deterministic composition
        combined = min(100, round(rule_part + model_part))
        if outcome.is_anomaly and anomaly_raw is not None:
            # An anomaly adds bounded pressure to the score; it is never treated
            # as a probability of fraud.
            combined = min(100, combined + 8)
        outcome.score = combined
        outcome.risk_category = category_from_score(
            combined,
            (
                self.settings.ai_fraud_review_threshold,
                self.settings.ai_fraud_high_threshold,
                self.settings.ai_fraud_critical_threshold,
            ),
        )

        # ---- 5. explanation
        want_explanation = (
            self.settings.ai_explainability_enabled if explain is None else explain
        )
        if want_explanation:
            outcome.explanation = self._explain(loaded, matrix, hits, features)
            outcome.narrative = outcome.explanation.narrative
        else:
            outcome.narrative = rules_narrative([hit.as_dict() for hit in hits])

        outcome.inference_ms = int((time.perf_counter() - started) * 1000)
        metrics.ai_inference_total.labels(model=RISK_MODEL_CODE, outcome="ok").inc()
        metrics.ai_inference_duration.labels(model=RISK_MODEL_CODE).observe(
            outcome.inference_ms / 1000.0
        )
        metrics.ai_model_predictions_total.labels(
            model=RISK_MODEL_CODE, category=outcome.risk_category
        ).inc()

        if persist:
            self._persist(
                organization_id=organization_id,
                transaction=transaction,
                outcome=outcome,
                correlation_id=correlation_id,
                create_alert=create_alert,
                actor_id=actor_id,
            )
        return outcome

    def _build_vector(
        self,
        organization_id: uuid.UUID,
        reader: CoreDataReader,
        transaction: TransactionProjection,
    ):
        """Build features using history strictly before this transaction."""
        account_id = transaction.source_account_id or transaction.destination_account_id
        builder = FeatureBuilder()
        if account_id is not None:
            account = reader.account(organization_id, account_id)
            history = reader.transactions_for_account(
                organization_id, account_id, until=transaction.created_at, limit=500
            )
            strict_prior = [t for t in history if t.created_at < transaction.created_at]
            if account is not None:
                builder.register_account_open(account_id, account.opened_at)
            for prior in sorted(strict_prior, key=lambda t: t.created_at):
                builder.observe(prior)
        return builder.build(transaction)

    def _explain(
        self,
        loaded: LoadedModel | None,
        matrix: np.ndarray,
        hits: list[RuleHit],
        features: dict[str, float],
    ) -> Explanation:
        if loaded is not None and self.settings.ai_explainability_enabled:
            try:
                explainer = ShapExplainer(
                    max_features=self.settings.ai_shap_max_features,
                    background_size=self.settings.ai_shap_background_samples,
                )
                explanation = explainer.explain(loaded.pipeline, matrix)
                confidence = confidence_from_history(features.get("history_size", 0.0))
                if confidence < 0.5 and explanation.is_reliable:
                    explanation.caveats = (
                        explanation.caveats
                        + f" Limited history ({features.get('history_size', 0)} prior "
                        "transactions), so attributions are less reliable."
                    )
                return explanation
            except Exception as exc:
                logger.warning("intelligence.explain_failed", error=str(exc)[:200])

        return Explanation(
            method="RULES_ONLY",
            base_value=None,
            output_value=float(rules_score(hits)),
            contributions=[],
            narrative=rules_narrative([hit.as_dict() for hit in hits]),
            caveats=(
                "No model explanation is available; this summary reflects only the "
                "deterministic rules, which are fully auditable."
            ),
            is_reliable=True,
        )

    # -------------------------------------------------------------- persistence
    def _persist(
        self,
        *,
        organization_id: uuid.UUID,
        transaction: TransactionProjection,
        outcome: ScoringOutcome,
        correlation_id: str | None,
        create_alert: bool,
        actor_id: uuid.UUID | None,
    ) -> None:
        now = datetime.now(UTC)
        version = self._serving_version(RISK_MODEL_CODE)
        prediction = self.session.execute(
            select(AIPrediction).where(
                AIPrediction.model_code == RISK_MODEL_CODE,
                AIPrediction.subject_type == "transaction",
                AIPrediction.subject_id == transaction.transaction_id,
            )
        ).scalar_one_or_none()
        if prediction is None:
            prediction = AIPrediction(
                organization_id=organization_id,
                model_code=RISK_MODEL_CODE,
                subject_type="transaction",
                subject_id=transaction.transaction_id,
                evaluated_at=now,
            )
            self.session.add(prediction)

        prediction.model_version_id = version.id if version else None
        prediction.model_version_number = version.version if version else None
        prediction.score = outcome.score
        anomaly_value = (
            None if outcome.anomaly_score is None else round(outcome.anomaly_score, 6)
        )
        prediction.anomaly_score = anomaly_value  # type: ignore[assignment]
        prediction.risk_category = outcome.risk_category
        prediction.is_anomaly = outcome.is_anomaly
        prediction.features = _round_features(outcome.features)
        prediction.triggered_rules = [hit.as_dict() for hit in outcome.rules]
        prediction.explanation_summary = outcome.narrative[:2000] if outcome.narrative else None
        prediction.evaluation_status = outcome.evaluation_status
        prediction.error_message = outcome.error_message
        prediction.inference_ms = outcome.inference_ms
        prediction.correlation_id = correlation_id
        prediction.evaluated_at = now
        self.session.flush()
        outcome.prediction_id = prediction.id

        if outcome.explanation is not None:
            payload = outcome.explanation.as_dict()
            explanation = AIExplanation(
                organization_id=organization_id,
                prediction_id=prediction.id,
                model_version_id=version.id if version else None,
                method=outcome.explanation.method,
                base_value=_decimal_or_none(outcome.explanation.base_value),
                output_value=_decimal_or_none(outcome.explanation.output_value),
                contributions=payload["contributions"],
                top_features=payload["top_features"],
                narrative=payload["narrative"][:4000] if payload.get("narrative") else None,
                caveats=payload["caveats"][:1000] if payload.get("caveats") else None,
                is_reliable=outcome.explanation.is_reliable,
                computed_at=now,
            )
            self.session.add(explanation)
            self.session.flush()
            outcome.explanation_id = explanation.id

        if create_alert and outcome.risk_category in (
            RiskCategory.HIGH.value,
            RiskCategory.CRITICAL.value,
        ):
            existing = self.session.execute(
                select(AIRiskAlert).where(
                    AIRiskAlert.subject_type == "transaction",
                    AIRiskAlert.subject_id == transaction.transaction_id,
                    AIRiskAlert.organization_id == organization_id,
                )
            ).scalar_one_or_none()
            if existing is None:
                account_id = transaction.source_account_id or transaction.destination_account_id
                alert = AIRiskAlert(
                    organization_id=organization_id,
                    prediction_id=prediction.id,
                    subject_type="transaction",
                    subject_id=transaction.transaction_id,
                    account_id=account_id,
                    severity=outcome.risk_category,
                    status=AlertStatus.OPEN.value,
                    title=f"{outcome.risk_category} risk on {transaction.reference}"[:240],
                    summary=(outcome.narrative or "")[:2000] or None,
                    score=outcome.score,
                    policy_code="fraud.default",
                    policy_version=1,
                    occurred_at=transaction.created_at,
                )
                self.session.add(alert)
                self.session.flush()
                outcome.alert_id = alert.id
                metrics.ai_alerts_generated_total.labels(severity=outcome.risk_category).inc()
            else:
                outcome.alert_id = existing.id
        self.session.flush()


def _round_features(features: dict[str, float]) -> dict[str, float]:
    """Persist a compact, bounded feature summary (not the raw model vector)."""
    keep = (
        "amount",
        "amount_to_baseline_ratio",
        "zscore_amount",
        "velocity_1h",
        "velocity_24h",
        "minutes_since_previous",
        "hour_of_day",
        "is_weekend",
        "is_round_amount",
        "is_just_below_threshold",
        "history_size",
    )
    return {
        name: round(float(features.get(name, 0.0)), 4)
        for name in keep
        if name in features
    }


def _decimal_or_none(value: float | None):
    from decimal import Decimal

    if value is None or not math.isfinite(value):
        return None
    return Decimal(str(round(value, 8)))


def feature_contract() -> dict[str, Any]:
    """Expose the feature contract for API/documentation purposes."""
    return {
        "version": FEATURE_VERSION,
        "feature_names": list(FEATURE_NAMES),
        "rule_weight": RULE_WEIGHT,
        "model_weight": MODEL_WEIGHT,
    }


__all__ = [
    "ANOMALY_MODEL_CODE",
    "RISK_MODEL_CODE",
    "FraudScoringService",
    "ScoringOutcome",
    "feature_contract",
]
