"""Explainability: SHAP-based local and global explanations.

Honest constraints, stated up front:

* SHAP attributes a model's *output* to its *inputs*. It does **not** establish
  causality. Every narrative generated here says "influenced", never "caused".
* TreeExplainer is exact for tree ensembles. For models where SHAP is not
  applicable, the service degrades to ``FEATURE_IMPORTANCE`` or ``RULES_ONLY``
  and declares the weaker method rather than fabricating attributions.
* If the explainer fails, the prediction is still returned; the explanation is
  marked ``is_reliable=False`` with a caveat. Explanations are never invented.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ledgercore.modules.intelligence.features.engineering import FEATURE_NAMES

#: Human-readable labels used in narratives. Falling back to the raw name is
#: deliberate: a missing label must not break an explanation.
FEATURE_LABELS: dict[str, str] = {
    "amount": "transaction amount",
    "log_amount": "transaction amount (log scale)",
    "amount_to_baseline_ratio": "amount relative to the account's usual value",
    "zscore_amount": "how far the amount sits from the account's norm",
    "minutes_since_previous": "time since the previous transaction",
    "log_minutes_since_previous": "time since the previous transaction (log scale)",
    "velocity_1h": "number of transactions in the last hour",
    "velocity_24h": "number of transactions in the last 24 hours",
    "transactions_last_7d": "transactions in the last 7 days",
    "count_deviation": "deviation from the expected transaction count",
    "hour_of_day": "hour of the day",
    "is_night": "operation during the night",
    "is_weekend": "operation on a weekend",
    "day_of_month": "day of the month",
    "currency_is_brl": "operation in BRL",
    "currency_is_usd": "operation in USD",
    "currency_is_eur": "operation in EUR",
    "type_is_transfer": "transaction is a transfer",
    "type_is_payment": "transaction is a payment",
    "type_is_withdrawal": "transaction is a withdrawal",
    "is_round_amount": "round amount",
    "is_just_below_threshold": "amount just below a reporting threshold",
    "historical_anomaly_count": "previous anomalies on this account",
    "historical_failure_rate": "historical failure rate of the account",
    "description_length": "description length",
    "history_size": "amount of prior history available",
    "account_age_days": "account age",
}

CAUSALITY_CAVEAT = (
    "SHAP attributions describe how the model's inputs influenced its output for "
    "this specific case. They do not prove causation and do not replace an "
    "investigation."
)


@dataclass(frozen=True, slots=True)
class FeatureContribution:
    feature: str
    label: str
    value: float
    shap_value: float
    direction: str  # "increases" | "decreases" | "neutral"
    relative_weight: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "label": self.label,
            "value": round(self.value, 6),
            "shap_value": round(self.shap_value, 6),
            "direction": self.direction,
            "relative_weight": round(self.relative_weight, 4),
        }


@dataclass(slots=True)
class Explanation:
    method: str
    base_value: float | None
    output_value: float | None
    contributions: list[FeatureContribution] = field(default_factory=list)
    narrative: str = ""
    caveats: str = CAUSALITY_CAVEAT
    is_reliable: bool = True

    def top_features(self, limit: int = 5) -> list[FeatureContribution]:
        ordered = sorted(self.contributions, key=lambda c: abs(c.shap_value), reverse=True)
        return ordered[:limit]

    def as_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "base_value": round(self.base_value, 6) if self.base_value is not None else None,
            "output_value": round(self.output_value, 6) if self.output_value is not None else None,
            "contributions": [c.as_dict() for c in self.contributions],
            "top_features": [c.as_dict() for c in self.top_features()],
            "narrative": self.narrative,
            "caveats": self.caveats,
            "is_reliable": self.is_reliable,
        }


def _label(feature: str) -> str:
    return FEATURE_LABELS.get(feature, feature.replace("_", " "))


def _direction(shap_value: float, epsilon: float = 1e-9) -> str:
    if shap_value > epsilon:
        return "increases"
    if shap_value < -epsilon:
        return "decreases"
    return "neutral"


class ShapExplainer:
    """Wraps SHAP with graceful degradation.

    The explainer is created lazily: importing SHAP is relatively expensive and
    must not happen on a cold path where no explanation was requested.
    """

    def __init__(self, *, max_features: int = 10, background_size: int = 100) -> None:
        self.max_features = max_features
        self.background_size = background_size

    # -------------------------------------------------------------- public
    def explain(
        self,
        pipeline: Any,
        matrix: np.ndarray,
        *,
        feature_names: tuple[str, ...] = FEATURE_NAMES,
        background: np.ndarray | None = None,
    ) -> Explanation:
        """Explain a single-row prediction."""
        if matrix.ndim == 1:
            matrix = matrix.reshape(1, -1)
        if matrix.shape[0] != 1:
            raise ValueError("explain() expects exactly one row")

        estimator, transformer = self._split_pipeline(pipeline)
        try:
            transformed = self._transform(transformer, matrix)
            return self._explain_with_shap(
                estimator, transformed, matrix[0], feature_names, background, transformer
            )
        except Exception as exc:
            return self._fallback(estimator, matrix[0], feature_names, str(exc))

    def global_importance(
        self,
        pipeline: Any,
        matrix: np.ndarray,
        *,
        feature_names: tuple[str, ...] = FEATURE_NAMES,
        max_rows: int = 200,
    ) -> dict[str, Any]:
        """Mean absolute SHAP value per feature across a sample."""
        sample = matrix[: min(len(matrix), max_rows)]
        if len(sample) == 0:
            return {"method": "NONE", "importance": [], "caveats": "no data"}
        estimator, transformer = self._split_pipeline(pipeline)
        try:
            import shap

            transformed = self._transform(transformer, sample)
            explainer = shap.TreeExplainer(estimator)
            values = explainer.shap_values(transformed)
            matrix_values = self._normalise_shap(values)
            mean_abs = np.abs(matrix_values).mean(axis=0)
            order = np.argsort(-mean_abs)
            importance = [
                {
                    "feature": feature_names[i] if i < len(feature_names) else f"f{i}",
                    "label": _label(feature_names[i] if i < len(feature_names) else f"f{i}"),
                    "mean_abs_shap": round(float(mean_abs[i]), 6),
                }
                for i in order[: self.max_features]
            ]
            return {
                "method": "SHAP",
                "importance": importance,
                "sample_rows": len(sample),
                "caveats": CAUSALITY_CAVEAT,
            }
        except Exception as exc:
            importance = self._impurity_importance(estimator, feature_names)
            return {
                "method": "FEATURE_IMPORTANCE",
                "importance": importance,
                "sample_rows": len(sample),
                "caveats": (
                    f"SHAP unavailable ({type(exc).__name__}); reporting the model's "
                    "built-in impurity importance, which is global and less precise."
                ),
            }

    # ------------------------------------------------------------- internals
    @staticmethod
    def _split_pipeline(pipeline: Any) -> tuple[Any, Any]:
        steps = getattr(pipeline, "steps", None)
        if not steps:
            return pipeline, None
        estimator = steps[-1][1]
        transformer = steps[0][1] if len(steps) > 1 else None
        return estimator, transformer

    @staticmethod
    def _transform(transformer: Any, matrix: np.ndarray) -> np.ndarray:
        return transformer.transform(matrix) if transformer is not None else matrix

    def _explain_with_shap(
        self,
        estimator: Any,
        transformed: np.ndarray,
        original_row: np.ndarray,
        feature_names: tuple[str, ...],
        background: np.ndarray | None,
        transformer: Any,
    ) -> Explanation:
        import shap

        explainer = shap.TreeExplainer(estimator)
        values = explainer.shap_values(transformed)
        row_values = self._normalise_shap(values, single=True)

        base = getattr(explainer, "expected_value", None)
        base_value = float(np.atleast_1d(base)[-1]) if base is not None else None
        output_value = float(np.asarray(transformed)[0].sum()) if base_value is not None else None
        if base_value is not None and output_value is not None:
            output_value = base_value + float(np.sum(row_values))

        total = float(np.sum(np.abs(row_values))) or 1.0
        contributions: list[FeatureContribution] = []
        for index, shap_value in enumerate(row_values):
            name = feature_names[index] if index < len(feature_names) else f"f{index}"
            value = float(original_row[index]) if index < len(original_row) else 0.0
            contributions.append(
                FeatureContribution(
                    feature=name,
                    label=_label(name),
                    value=value,
                    shap_value=float(shap_value),
                    direction=_direction(float(shap_value)),
                    relative_weight=abs(float(shap_value)) / total,
                )
            )

        top = sorted(contributions, key=lambda c: abs(c.shap_value), reverse=True)[
            : self.max_features
        ]
        return Explanation(
            method="SHAP",
            base_value=base_value,
            output_value=output_value,
            contributions=top,
            narrative=build_narrative(top),
            caveats=CAUSALITY_CAVEAT,
            is_reliable=True,
        )

    @staticmethod
    def _normalise_shap(values: Any, *, single: bool = False) -> np.ndarray:
        """SHAP returns different shapes per model/task; normalise to (n, features)."""
        if isinstance(values, list):
            # Binary classification: [class0, class1]; take the positive class.
            array = np.asarray(values[-1], dtype=float)
        else:
            array = np.asarray(values, dtype=float)
        if array.ndim == 3:
            # (rows, features, classes)
            array = array[:, :, -1]
        if single and array.ndim == 1:
            return array
        if single and array.ndim == 2:
            return array[0]
        if array.ndim == 1:
            return array.reshape(1, -1)
        return array

    def _fallback(
        self, estimator: Any, row: np.ndarray, feature_names: tuple[str, ...], error: str
    ) -> Explanation:
        importance = self._impurity_importance(estimator, feature_names)
        if not importance:
            return Explanation(
                method="NONE",
                base_value=None,
                output_value=None,
                contributions=[],
                narrative=(
                    "No reliable explanation is available for this model. "
                    "Review the underlying rule evidence instead."
                ),
                caveats=(
                    f"SHAP could not explain this model ({type(error).__name__}). "
                    "No attribution is fabricated."
                ),
                is_reliable=False,
            )
        contributions = [
            FeatureContribution(
                feature=item["feature"],
                label=item["label"],
                value=float(row[FEATURE_NAMES.index(item["feature"])])
                if item["feature"] in FEATURE_NAMES
                else 0.0,
                shap_value=float(item["importance"]),
                direction="increases",
                relative_weight=float(item["importance"]),
            )
            for item in importance[: self.max_features]
        ]
        return Explanation(
            method="FEATURE_IMPORTANCE",
            base_value=None,
            output_value=None,
            contributions=contributions,
            narrative=(
                "Exact local attributions are unavailable. The features below are the "
                "model's global drivers, shown for context only."
            ),
            caveats=(
                f"SHAP failed ({type(error).__name__}); these are global impurity "
                "importances, not per-case attributions."
            ),
            is_reliable=False,
        )

    @staticmethod
    def _impurity_importance(
        estimator: Any, feature_names: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        raw = getattr(estimator, "feature_importances_", None)
        if raw is None:
            return []
        array = np.asarray(raw, dtype=float)
        total = float(array.sum()) or 1.0
        order = np.argsort(-array)
        return [
            {
                "feature": feature_names[i] if i < len(feature_names) else f"f{i}",
                "label": _label(feature_names[i] if i < len(feature_names) else f"f{i}"),
                "importance": round(float(array[i]) / total, 6),
            }
            for i in order[:10]
        ]


def build_narrative(contributions: list[FeatureContribution], *, limit: int = 4) -> str:
    """Plain-language summary. Never claims causation."""
    if not contributions:
        return "The model produced no attributable feature contributions."

    ordered = sorted(contributions, key=lambda c: abs(c.shap_value), reverse=True)[:limit]
    increasing = [c for c in ordered if c.direction == "increases"]
    decreasing = [c for c in ordered if c.direction == "decreases"]

    parts: list[str] = []
    if increasing:
        names = ", ".join(c.label for c in increasing)
        parts.append(f"raised the risk score: {names}")
    if decreasing:
        names = ", ".join(c.label for c in decreasing)
        parts.append(f"lowered the risk score: {names}")
    if not parts:
        return "No feature moved the score materially for this case."

    return (
        "The model's output was most influenced by features that " + "; and ".join(parts) + "."
    )


def rules_narrative(hits: list[dict[str, Any]]) -> str:
    """Narrative for the deterministic layer, used when no model is available."""
    if not hits:
        return "No deterministic rule was triggered for this operation."
    ordered = sorted(hits, key=lambda h: h.get("weight", 0), reverse=True)
    described = "; ".join(f"{h.get('description', h.get('code'))}" for h in ordered[:4])
    return f"Deterministic rules triggered: {described}."


def confidence_from_history(history_size: float) -> float:
    """Confidence that an explanation is meaningful, based on available history.

    With little history, rolling features are sentinels and attributions are
    less trustworthy. This is surfaced rather than hidden.
    """
    if history_size <= 0:
        return 0.0
    return round(min(1.0, math.log1p(history_size) / math.log1p(30)), 3)


__all__ = [
    "CAUSALITY_CAVEAT",
    "FEATURE_LABELS",
    "Explanation",
    "FeatureContribution",
    "ShapExplainer",
    "build_narrative",
    "confidence_from_history",
    "rules_narrative",
]
