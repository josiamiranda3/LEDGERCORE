"""End-to-end training orchestration.

One command produces a reproducible, governed model:

```
dataset (seed) → split (no leakage) → train → evaluate → register
              → quality gate → (optional) activate
```

Every step is recorded: the dataset version, the split strategy, the seed, the
feature version, the metrics, the baseline it was compared against, and the
artifact checksum. That is what makes "the model" an auditable artefact rather
than a file on someone's laptop.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.intelligence.data.synthetic import (
    GeneratedDataset,
    SplitStrategy,
    generate_dataset,
    split_dataset,
    verify_no_leakage,
)
from ledgercore.modules.intelligence.features.engineering import (
    FEATURE_NAMES,
    FEATURE_VERSION,
    rows_to_matrix,
)
from ledgercore.modules.intelligence.mlops.registry import (
    MlflowTracker,
    ModelRegistryService,
)
from ledgercore.modules.intelligence.models import ModelKind
from ledgercore.modules.intelligence.training.pipeline import (
    anomaly_metrics,
    baseline_metrics,
    classification_metrics,
    train_isolation_forest,
    train_random_forest,
)
from ledgercore.shared.exceptions import ValidationError
from ledgercore.shared.observability.logging import get_logger

logger = get_logger("intelligence.training")

RISK_MODEL_CODE = "fraud.risk_classifier"
ANOMALY_MODEL_CODE = "fraud.anomaly_detector"


@dataclass(slots=True)
class TrainedModelSummary:
    model_code: str
    model_id: uuid.UUID
    version_id: uuid.UUID
    version: int
    algorithm: str
    status: str
    metrics: dict[str, Any] = field(default_factory=dict)
    baseline_metrics: dict[str, Any] = field(default_factory=dict)
    artifact_path: str = ""
    dataset_version_id: uuid.UUID | None = None
    duration_seconds: float = 0.0
    is_serving: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "model_code": self.model_code,
            "model_id": str(self.model_id),
            "version_id": str(self.version_id),
            "version": self.version,
            "algorithm": self.algorithm,
            "status": self.status,
            "metrics": self.metrics,
            "baseline_metrics": self.baseline_metrics,
            "artifact_path": self.artifact_path,
            "dataset_version_id": str(self.dataset_version_id) if self.dataset_version_id else None,
            "duration_seconds": self.duration_seconds,
            "is_serving": self.is_serving,
        }


@dataclass(slots=True)
class TrainingOutcome:
    dataset_rows: int
    dataset_version_id: uuid.UUID
    seed: int
    split: dict[str, int]
    leakage_check: dict[str, Any]
    models: list[TrainedModelSummary] = field(default_factory=list)
    activated: bool = False
    mlflow_run_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset_rows": self.dataset_rows,
            "dataset_version_id": str(self.dataset_version_id),
            "seed": self.seed,
            "split": self.split,
            "leakage_check": self.leakage_check,
            "models": [m.as_dict() for m in self.models],
            "activated": self.activated,
            "mlflow_run_id": self.mlflow_run_id,
            "disclaimer": (
                "Trained on SYNTHETIC data. Metrics indicate that the pipeline works; "
                "they are not evidence of production fraud-detection quality."
            ),
        }


class TrainingOrchestrator:
    """Trains the fraud models and registers them under governance."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.registry = ModelRegistryService(session, self.settings)
        self.tracker = MlflowTracker(self.settings)

    def run(
        self,
        *,
        seed: int | None = None,
        n_entities: int = 120,
        days: int = 120,
        activate: bool | None = None,
        triggered_by: uuid.UUID | None = None,
        dataset_name: str = "synthetic-transactions",
    ) -> TrainingOutcome:
        seed = seed if seed is not None else self.settings.ai_default_model_seed
        activate = self.settings.ai_auto_activate_models if activate is None else activate

        # ---- 1. dataset
        dataset: GeneratedDataset = generate_dataset(
            name=dataset_name, seed=seed, n_entities=n_entities, days=days
        )
        if dataset.row_count < self.settings.ai_min_training_rows:
            raise ValidationError(
                "generated dataset is too small to train on",
                code="dataset_too_small",
                details={"rows": dataset.row_count, "minimum": self.settings.ai_min_training_rows},
            )

        labels = dataset.label_distribution()
        if labels.get("fraud", 0) < 20 or labels.get("anomaly", 0) < 20:
            raise ValidationError(
                "generated dataset does not contain enough positive labels",
                code="dataset_labels_insufficient",
                details=labels,
            )

        dataset_version = self.registry.register_dataset(
            name=dataset.name,
            version=dataset.version,
            generator="synthetic.generate_dataset",
            row_count=dataset.row_count,
            seed=seed,
            feature_version=FEATURE_VERSION,
            label_distribution=labels,
            scenario_distribution=dataset.scenario_distribution(),
            checksum=dataset.checksum(),
            schema_payload={"features": list(FEATURE_NAMES), "feature_version": FEATURE_VERSION},
            notes="Synthetic dataset. Not real financial data.",
        )

        # ---- 2. leak-free split
        split = split_dataset(dataset.rows, strategy=SplitStrategy.ENTITY)
        no_leak, problems = verify_no_leakage(split, SplitStrategy.ENTITY)
        if not no_leak:
            raise ValidationError(
                "dataset split violates the no-leakage contract",
                code="dataset_leakage",
                details={"problems": problems},
            )

        X_train = rows_to_matrix(split.train)
        y_fraud_train = np.asarray([int(r["is_fraud"]) for r in split.train], dtype=int)
        X_test = rows_to_matrix(split.test)
        y_fraud_test = np.asarray([int(r["is_fraud"]) for r in split.test], dtype=int)
        y_anomaly_test = np.asarray([int(r["is_anomaly"]) for r in split.test], dtype=int)

        output_dir = Path(self.settings.ai_models_dir)
        outcome = TrainingOutcome(
            dataset_rows=dataset.row_count,
            dataset_version_id=dataset_version.id,
            seed=seed,
            split=split.summary(),
            leakage_check={"passed": no_leak, "problems": problems},
        )

        # ---- 3. supervised classifier
        risk_model = self.registry.ensure_model(
            code=RISK_MODEL_CODE,
            name="Fraud risk classifier",
            model_kind=ModelKind.RISK_CLASSIFICATION,
            task="classification",
            description="Supervised risk classification over engineered transaction features.",
        )
        run = self.registry.start_training_run(
            model_id=risk_model.id,
            algorithm="RandomForestClassifier",
            dataset_version_id=dataset_version.id,
            seed=seed,
            hyperparameters={"n_estimators": 200, "max_depth": 12, "class_weight": "balanced_subsample"},
            triggered_by=triggered_by,
        )
        try:
            pipeline, result = train_random_forest(
                X_train, y_fraud_train, output_dir=output_dir, seed=seed,
                model_code=RISK_MODEL_CODE,
            )
            probabilities = pipeline.predict_proba(X_test)[:, 1]
            predictions = (probabilities >= 0.5).astype(int)
            metrics = classification_metrics(y_fraud_test, predictions, probabilities)
            baseline = baseline_metrics(y_fraud_test)

            version = self.registry.register_version(
                model=risk_model,
                algorithm=result.algorithm,
                artifact_path=result.artifact_path,
                artifact_sha256=result.artifact_sha256,
                feature_names=result.feature_names,
                hyperparameters=result.hyperparameters,
                metrics=metrics,
                dataset_version_id=dataset_version.id,
                training_rows=result.row_count,
                training_seed=seed,
                library_versions=result.library_versions,
            )
            self.registry.record_evaluation(
                version_id=version.id,
                metrics=metrics,
                baseline_metrics=baseline,
                split="test",
                sample_count=len(y_fraud_test),
                dataset_version_id=dataset_version.id,
                notes="Held-out test split, entity-disjoint from training.",
            )
            self.registry.finish_training_run(
                run, metrics=metrics, row_count=result.row_count,
                feature_count=len(FEATURE_NAMES), model_version_id=version.id,
            )
            outcome.models.append(
                TrainedModelSummary(
                    model_code=RISK_MODEL_CODE,
                    model_id=risk_model.id,
                    version_id=version.id,
                    version=version.version,
                    algorithm=result.algorithm,
                    status=version.status,
                    metrics=metrics,
                    baseline_metrics=baseline,
                    artifact_path=result.artifact_path,
                    dataset_version_id=dataset_version.id,
                    duration_seconds=result.duration_seconds,
                )
            )
        except Exception as exc:
            self.registry.finish_training_run(
                run, metrics={}, row_count=0, feature_count=0, error=str(exc)
            )
            raise

        # ---- 4. unsupervised anomaly detector
        anomaly_model = self.registry.ensure_model(
            code=ANOMALY_MODEL_CODE,
            name="Transaction anomaly detector",
            model_kind=ModelKind.ANOMALY_DETECTION,
            task="anomaly_detection",
            description="Isolation Forest over engineered transaction features.",
        )
        anomaly_run = self.registry.start_training_run(
            model_id=anomaly_model.id,
            algorithm="IsolationForest",
            dataset_version_id=dataset_version.id,
            seed=seed,
            hyperparameters={"n_estimators": 200, "contamination": 0.10},
            triggered_by=triggered_by,
        )
        try:
            iso_pipeline, iso_result = train_isolation_forest(
                X_train, output_dir=output_dir, seed=seed, model_code=ANOMALY_MODEL_CODE
            )
            scores = -iso_pipeline.decision_function(X_test)
            iso_metrics = anomaly_metrics(
                y_anomaly_test, iso_pipeline.predict(X_test), scores, k=300
            )
            anomaly_version = self.registry.register_version(
                model=anomaly_model,
                algorithm=iso_result.algorithm,
                artifact_path=iso_result.artifact_path,
                artifact_sha256=iso_result.artifact_sha256,
                feature_names=iso_result.feature_names,
                hyperparameters=iso_result.hyperparameters,
                metrics=iso_metrics,
                dataset_version_id=dataset_version.id,
                training_rows=iso_result.row_count,
                training_seed=seed,
                library_versions=iso_result.library_versions,
                notes=(
                    "Anomaly score is NOT a fraud probability. Contamination is an "
                    "assumption, not a learned parameter."
                ),
            )
            self.registry.record_evaluation(
                version_id=anomaly_version.id,
                metrics=iso_metrics,
                split="test",
                sample_count=len(y_anomaly_test),
                dataset_version_id=dataset_version.id,
                notes="Labels used for evaluation only; training was unsupervised.",
            )
            self.registry.finish_training_run(
                anomaly_run, metrics=iso_metrics, row_count=iso_result.row_count,
                feature_count=len(FEATURE_NAMES), model_version_id=anomaly_version.id,
            )
            outcome.models.append(
                TrainedModelSummary(
                    model_code=ANOMALY_MODEL_CODE,
                    model_id=anomaly_model.id,
                    version_id=anomaly_version.id,
                    version=anomaly_version.version,
                    algorithm=iso_result.algorithm,
                    status=anomaly_version.status,
                    metrics=iso_metrics,
                    artifact_path=iso_result.artifact_path,
                    dataset_version_id=dataset_version.id,
                    duration_seconds=iso_result.duration_seconds,
                )
            )
        except Exception as exc:
            self.registry.finish_training_run(
                anomaly_run, metrics={}, row_count=0, feature_count=0, error=str(exc)
            )
            raise

        # ---- 5. governance: validate → approve → (optionally) activate
        for summary in outcome.models:
            try:
                self.registry.validate(summary.version_id)
                self.registry.approve(
                    summary.version_id,
                    approved_by=triggered_by,
                    note="Automatic approval after passing configured quality gates.",
                )
            except ValidationError as exc:
                logger.warning(
                    "intelligence.quality_gate_failed",
                    model=summary.model_code,
                    details=exc.details,
                )
                continue
            if activate:
                try:
                    activated = self.registry.activate(summary.version_id)
                    summary.is_serving = True
                    summary.status = activated.status
                    outcome.activated = True
                except Exception as exc:
                    logger.warning(
                        "intelligence.activation_failed",
                        model=summary.model_code,
                        error=str(exc)[:200],
                    )

        # ---- 6. optional MLflow tracking
        primary = outcome.models[0] if outcome.models else None
        if primary is not None:
            outcome.mlflow_run_id = self.tracker.log_training(
                run_name=f"{primary.model_code}-v{primary.version}-{datetime.now(UTC):%Y%m%dT%H%M%S}",
                parameters={
                    "seed": seed,
                    "n_entities": n_entities,
                    "days": days,
                    "feature_version": FEATURE_VERSION,
                    "split_strategy": SplitStrategy.ENTITY.value,
                    "dataset_checksum": dataset.checksum(),
                },
                metrics_payload={
                    k: float(v)
                    for k, v in primary.metrics.items()
                    if isinstance(v, int | float)
                },
                artifacts=[Path(primary.artifact_path)] if primary.artifact_path else None,
            )

        self.session.flush()
        logger.info(
            "intelligence.training_completed",
            rows=dataset.row_count,
            models=[m.model_code for m in outcome.models],
            activated=outcome.activated,
        )
        return outcome


def ensure_models_trained(
    session: Session, settings: Settings | None = None, *, seed: int | None = None
) -> TrainingOutcome:
    """Idempotent helper used by the CLI and by ``make ai-train``."""
    orchestrator = TrainingOrchestrator(session, settings)
    result = orchestrator.run(seed=seed)
    session.commit()
    return result


__all__ = [
    "ANOMALY_MODEL_CODE",
    "RISK_MODEL_CODE",
    "TrainedModelSummary",
    "TrainingOrchestrator",
    "TrainingOutcome",
    "ensure_models_trained",
]
