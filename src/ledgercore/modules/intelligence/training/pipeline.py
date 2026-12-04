"""Model training, evaluation and artefact management.

Everything here is pure scikit-learn + joblib: no network, no GPU, no paid
service. Training is deterministic for a fixed seed.

Artefacts are written to ``settings.ai_models_dir`` as a joblib bundle plus a
JSON sidecar describing the feature contract, metrics and library versions, so a
model can always be traced back to what produced it (ADR-017 / MLOps).
"""

from __future__ import annotations

import hashlib
import json
import math
import platform
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import IsolationForest, RandomForestClassifier
from sklearn.metrics import (
    average_precision_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from ledgercore.modules.intelligence.features.engineering import FEATURE_NAMES, FEATURE_VERSION

#: Bumped when the training procedure changes materially.
TRAINING_VERSION = "1.0.0"


@dataclass(slots=True)
class TrainingResult:
    algorithm: str
    artifact_path: str
    artifact_sha256: str
    metrics: dict[str, Any]
    baseline_metrics: dict[str, Any]
    hyperparameters: dict[str, Any]
    feature_names: list[str]
    feature_version: str
    row_count: int
    seed: int
    duration_seconds: float
    library_versions: dict[str, str] = field(default_factory=dict)
    trained_at: datetime = field(default_factory=lambda: datetime.now(UTC))


# ------------------------------------------------------------------ helpers
def _library_versions() -> dict[str, str]:
    return {
        "scikit-learn": sklearn.__version__,
        "numpy": np.__version__,
        "python": platform.python_version(),
        "feature_version": FEATURE_VERSION,
        "training_version": TRAINING_VERSION,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_models_dir(base_dir: str | Path) -> Path:
    path = Path(base_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


# ------------------------------------------------------- classification model
def train_random_forest(
    X_train: np.ndarray,
    y_train: np.ndarray,
    *,
    output_dir: str | Path,
    seed: int = 42,
    n_estimators: int = 200,
    max_depth: int | None = 12,
    min_samples_leaf: int = 5,
    class_weight: str | dict | None = "balanced_subsample",
    model_code: str = "fraud.risk_classifier",
) -> tuple[Pipeline, TrainingResult]:
    """Train the supervised risk classifier.

    ``class_weight="balanced_subsample"`` is deliberate: fraud is rare, and an
    unweighted forest would predict "legitimate" almost always while looking
    accurate.
    """
    if X_train.shape[0] < 50:
        raise ValueError("not enough training rows for a supervised model")
    if len(np.unique(y_train)) < 2:
        raise ValueError("training data must contain both classes")

    started = time.perf_counter()
    pipeline = Pipeline(
        steps=[
            ("scaler", StandardScaler()),
            (
                "classifier",
                RandomForestClassifier(
                    n_estimators=n_estimators,
                    max_depth=max_depth,
                    min_samples_leaf=min_samples_leaf,
                    class_weight=class_weight,
                    random_state=seed,
                    n_jobs=-1,
                ),
            ),
        ]
    )
    pipeline.fit(X_train, y_train)
    duration = time.perf_counter() - started

    output = ensure_models_dir(output_dir)
    artifact = output / f"{model_code.replace('.', '_')}_rf_{uuid.uuid4().hex[:8]}.joblib"
    joblib.dump(pipeline, artifact)

    hyperparameters = {
        "n_estimators": n_estimators,
        "max_depth": max_depth,
        "min_samples_leaf": min_samples_leaf,
        "class_weight": class_weight,
    }
    result = TrainingResult(
        algorithm="RandomForestClassifier",
        artifact_path=str(artifact),
        artifact_sha256=_sha256_file(artifact),
        metrics={},
        baseline_metrics={},
        hyperparameters=hyperparameters,
        feature_names=list(FEATURE_NAMES),
        feature_version=FEATURE_VERSION,
        row_count=int(X_train.shape[0]),
        seed=seed,
        duration_seconds=round(duration, 3),
        library_versions=_library_versions(),
    )
    _write_sidecar(artifact, result)
    return pipeline, result


def train_isolation_forest(
    X_train: np.ndarray,
    *,
    output_dir: str | Path,
    seed: int = 42,
    n_estimators: int = 200,
    contamination: float = 0.05,
    model_code: str = "fraud.anomaly_detector",
) -> tuple[Pipeline, TrainingResult]:
    """Unsupervised anomaly detector.

    ``contamination`` is an assumption about the outlier rate, not a learned
    quantity. It is recorded in the artefact so nobody mistakes the anomaly
    score for a calibrated fraud probability.
    """
    if X_train.shape[0] < 50:
        raise ValueError("not enough training rows for an anomaly model")

    started = time.perf_counter()
    pipeline = Pipeline(
        steps=[
            ("scaler", StandardScaler()),
            (
                "detector",
                IsolationForest(
                    n_estimators=n_estimators,
                    contamination=contamination,
                    random_state=seed,
                    n_jobs=-1,
                ),
            ),
        ]
    )
    pipeline.fit(X_train)
    duration = time.perf_counter() - started

    output = ensure_models_dir(output_dir)
    artifact = output / f"{model_code.replace('.', '_')}_if_{uuid.uuid4().hex[:8]}.joblib"
    joblib.dump(pipeline, artifact)

    result = TrainingResult(
        algorithm="IsolationForest",
        artifact_path=str(artifact),
        artifact_sha256=_sha256_file(artifact),
        metrics={"contamination_assumption": contamination},
        baseline_metrics={},
        hyperparameters={"n_estimators": n_estimators, "contamination": contamination},
        feature_names=list(FEATURE_NAMES),
        feature_version=FEATURE_VERSION,
        row_count=int(X_train.shape[0]),
        seed=seed,
        duration_seconds=round(duration, 3),
        library_versions=_library_versions(),
    )
    _write_sidecar(artifact, result)
    return pipeline, result


def _write_sidecar(artifact: Path, result: TrainingResult) -> None:
    sidecar = artifact.with_suffix(".json")
    payload = {
        "algorithm": result.algorithm,
        "feature_names": result.feature_names,
        "feature_version": result.feature_version,
        "hyperparameters": result.hyperparameters,
        "row_count": result.row_count,
        "seed": result.seed,
        "trained_at": result.trained_at.isoformat(),
        "library_versions": result.library_versions,
        "artifact_sha256": result.artifact_sha256,
    }
    sidecar.write_text(json.dumps(payload, indent=2), encoding="utf-8")


# ------------------------------------------------------------------ metrics
def classification_metrics(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    y_scores: np.ndarray | None = None,
) -> dict[str, float]:
    """Full metric set for the supervised classifier."""
    metrics: dict[str, float] = {
        "precision": round(float(precision_score(y_true, y_pred, zero_division=0)), 4),
        "recall": round(float(recall_score(y_true, y_pred, zero_division=0)), 4),
        "f1": round(float(f1_score(y_true, y_pred, zero_division=0)), 4),
    }
    if y_scores is not None and len(np.unique(y_true)) > 1:
        metrics["roc_auc"] = round(float(roc_auc_score(y_true, y_scores)), 4)
        metrics["pr_auc"] = round(float(average_precision_score(y_true, y_scores)), 4)
    else:
        metrics.setdefault("roc_auc", 0.0)
        metrics.setdefault("pr_auc", 0.0)

    matrix = confusion_matrix(y_true, y_pred, labels=[0, 1])
    tn, fp, fn, tp = (int(matrix[0][0]), int(matrix[0][1]), int(matrix[1][0]), int(matrix[1][1]))
    metrics["true_negatives"] = tn
    metrics["false_positives"] = fp
    metrics["false_negatives"] = fn
    metrics["true_positives"] = tp
    metrics["false_positive_rate"] = round(fp / (fp + tn), 4) if (fp + tn) else 0.0
    metrics["false_negative_rate"] = round(fn / (fn + tp), 4) if (fn + tp) else 0.0
    metrics["accuracy"] = round((tp + tn) / max(1, tp + tn + fp + fn), 4)
    return metrics


def baseline_metrics(y_true: np.ndarray) -> dict[str, float]:
    """The trivial baseline: "everything is legitimate".

    Any model that does not clearly beat this on recall/F1 is not earning its
    complexity, and the evaluation reports both so the comparison is explicit.
    """
    zeros = np.zeros(len(y_true), dtype=int)
    return classification_metrics(y_true, zeros, np.zeros(len(y_true)))


def anomaly_metrics(
    y_true: np.ndarray,
    predictions: np.ndarray,
    anomaly_scores: np.ndarray,
    *,
    k: int = 100,
) -> dict[str, float]:
    """Metrics for the unsupervised detector, using labels only for evaluation.

    ``anomaly_scores`` must follow one convention throughout this module:
    **higher means more anomalous**. ``LoadedModel.anomaly_scores`` negates
    scikit-learn's ``decision_function`` to honour it.

    ``precision_at_k``/``recall_at_k`` measure how many of the top-K most
    anomalous rows are genuinely anomalous — the metric that matters when an
    analyst can only review K alerts.
    """
    predicted_anomalies = int(np.sum(predictions == -1))
    metrics: dict[str, float] = {
        "predicted_anomaly_rate": round(predicted_anomalies / max(1, len(predictions)), 4),
        "mean_anomaly_score": round(float(np.mean(anomaly_scores)), 4),
    }
    if len(np.unique(y_true)) > 1:
        metrics["roc_auc_unsupervised"] = round(float(roc_auc_score(y_true, anomaly_scores)), 4)

    if k > 0 and len(anomaly_scores) >= k:
        # Descending order: index 0 is the *most* anomalous row.
        top_k = np.argsort(-anomaly_scores)[:k]
        true_positives = int(np.sum(y_true[top_k] == 1))
        total_positives = int(np.sum(y_true == 1))
        metrics["precision_at_k"] = round(true_positives / k, 4)
        metrics["recall_at_k"] = round(true_positives / max(1, total_positives), 4)
        metrics["k"] = float(k)
    return metrics


# ---------------------------------------------------------------- inference
@dataclass(slots=True)
class LoadedModel:
    """A model loaded from disk, with its declared contract."""

    pipeline: Any
    feature_names: tuple[str, ...]
    feature_version: str
    algorithm: str
    artifact_path: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def predict_proba(self, matrix: np.ndarray) -> np.ndarray:
        return self.pipeline.predict_proba(matrix)[:, 1]

    def anomaly_scores(self, matrix: np.ndarray) -> np.ndarray:
        # decision_function: lower = more anomalous. Negated so higher = worse.
        return -self.pipeline.decision_function(matrix)

    def predict_anomaly(self, matrix: np.ndarray) -> np.ndarray:
        return self.pipeline.predict(matrix)


def load_model(artifact_path: str | Path, *, joblib_module: Any = joblib) -> LoadedModel:
    """Load an artefact and validate its feature contract.

    A model trained on a different feature version is refused: predicting with
    mismatched features would produce confident nonsense.
    """
    path = Path(artifact_path)
    if not path.exists():
        raise FileNotFoundError(f"model artefact not found: {path}")
    sidecar = path.with_suffix(".json")
    metadata: dict[str, Any] = {}
    if sidecar.exists():
        metadata = json.loads(sidecar.read_text(encoding="utf-8"))

    declared = tuple(metadata.get("feature_names") or FEATURE_NAMES)
    if declared != FEATURE_NAMES:
        raise ValueError(
            "model was trained with a different feature contract; retrain or migrate it"
        )
    declared_version = str(metadata.get("feature_version") or FEATURE_VERSION)
    if declared_version != FEATURE_VERSION:
        raise ValueError(
            f"model feature_version {declared_version} != current {FEATURE_VERSION}"
        )

    pipeline = joblib_module.load(path)
    return LoadedModel(
        pipeline=pipeline,
        feature_names=declared,
        feature_version=declared_version,
        algorithm=str(metadata.get("algorithm") or type(pipeline).__name__),
        artifact_path=str(path),
        metadata=metadata,
    )


def score_to_int(probability: float) -> int:
    """Map a 0..1 probability to the 0..100 integer score used across the API."""
    if math.isnan(probability):
        return 0
    return round(min(1.0, max(0.0, probability)) * 100)


def category_from_score(score: int, thresholds: tuple[int, int, int] = (45, 65, 85)) -> str:
    """Deterministic category mapping (policy-tunable, not model-tunable)."""
    review, high, critical = thresholds
    if score >= critical:
        return "CRITICAL"
    if score >= high:
        return "HIGH"
    if score >= review:
        return "MEDIUM"
    return "LOW"


__all__ = [
    "TRAINING_VERSION",
    "LoadedModel",
    "TrainingResult",
    "anomaly_metrics",
    "baseline_metrics",
    "category_from_score",
    "classification_metrics",
    "ensure_models_dir",
    "load_model",
    "score_to_int",
    "train_isolation_forest",
    "train_random_forest",
]
