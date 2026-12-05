
"""MLOps: model registry, governance lifecycle, evaluation persistence and drift.

Governance rules enforced in code *and* at the database level:

* A model version cannot be marked ``is_serving`` unless it is ``APPROVED`` (or
  already ``ACTIVE``) — a CHECK constraint backs the service rule.
* Activation is never automatic: ``ai_auto_activate_models`` defaults to false,
  and even when enabled, only ``VALIDATED`` versions that pass the metric gate
  are promoted.
* Every evaluation, training run and drift event is persisted with enough
  context to reconstruct the decision.

MLflow is optional. When unavailable, artefacts are still written to disk with
their sidecar metadata, so governance does not depend on the tracking server.
"""

from __future__ import annotations

import http.client
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.intelligence.models import (
    AIDatasetVersion,
    AIDriftEvent,
    AIEvaluation,
    AIModel,
    AIModelVersion,
    AITrainingRun,
    DriftKind,
    EvaluationStatus,
    ModelKind,
    ModelStatus,
)
from ledgercore.shared.exceptions import ConflictError, NotFoundError, ValidationError
from ledgercore.shared.observability.logging import get_logger
from ledgercore.shared.observability.metrics import metrics

logger = get_logger("intelligence.mlops")

QUALITY_GATES: dict[str, dict[str, float]] = {
    ModelKind.RISK_CLASSIFICATION.value: {"roc_auc": 0.70, "recall": 0.55},
    ModelKind.ANOMALY_DETECTION.value: {"precision_at_k": 0.40},
    ModelKind.FORECASTING.value: {"smape": 60.0},
    ModelKind.RECONCILIATION_MATCHER.value: {},
}


@dataclass(slots=True)
class DriftResult:
    drift_kind: str
    feature_name: str | None
    statistic: str
    value: float
    threshold: float
    is_significant: bool
    severity: str
    details: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "drift_kind": self.drift_kind,
            "feature_name": self.feature_name,
            "statistic": self.statistic,
            "value": round(self.value, 6),
            "threshold": self.threshold,
            "is_significant": self.is_significant,
            "severity": self.severity,
            "details": self.details,
        }


def population_stability_index(
    reference: np.ndarray, current: np.ndarray, *, buckets: int = 10
) -> float:
    """PSI between two samples. > 0.2 conventionally indicates drift."""
    if len(reference) == 0 or len(current) == 0:
        return 0.0

    edges = np.unique(np.quantile(reference, np.linspace(0, 1, buckets + 1)))

    if len(edges) < 3:
        return 0.0

    edges[0] = -np.inf
    edges[-1] = np.inf

    ref_counts, _ = np.histogram(reference, bins=edges)
    cur_counts, _ = np.histogram(current, bins=edges)

    ref_share = np.clip(ref_counts / max(1, ref_counts.sum()), 1e-6, None)
    cur_share = np.clip(cur_counts / max(1, cur_counts.sum()), 1e-6, None)

    return float(np.sum((cur_share - ref_share) * np.log(cur_share / ref_share)))


def severity_from_psi(psi: float) -> str:
    if psi >= 0.5:
        return "CRITICAL"
    if psi >= 0.25:
        return "HIGH"
    if psi >= 0.1:
        return "MEDIUM"
    return "LOW"


def detect_feature_drift(
    reference: np.ndarray,
    current: np.ndarray,
    *,
    feature_names: tuple[str, ...],
    threshold: float = 0.2,
) -> list[DriftResult]:
    """Per-feature PSI across the full feature matrix."""
    if reference.ndim != 2 or current.ndim != 2:
        raise ValueError("expected 2-D feature matrices")

    results: list[DriftResult] = []

    for index in range(reference.shape[1]):
        psi = population_stability_index(reference[:, index], current[:, index])
        name = feature_names[index] if index < len(feature_names) else f"f{index}"

        results.append(
            DriftResult(
                drift_kind=DriftKind.FEATURE.value,
                feature_name=name,
                statistic="PSI",
                value=psi,
                threshold=threshold,
                is_significant=psi >= threshold,
                severity=severity_from_psi(psi),
                details={
                    "reference_size": len(reference),
                    "current_size": len(current),
                },
            )
        )

    results.sort(key=lambda result: result.value, reverse=True)
    return results


def detect_prediction_drift(
    reference_scores: np.ndarray,
    current_scores: np.ndarray,
    *,
    threshold: float = 0.2,
) -> DriftResult:
    psi = population_stability_index(reference_scores, current_scores)

    return DriftResult(
        drift_kind=DriftKind.PREDICTION.value,
        feature_name="risk_score",
        statistic="PSI",
        value=psi,
        threshold=threshold,
        is_significant=psi >= threshold,
        severity=severity_from_psi(psi),
        details={
            "reference_mean": (
                float(np.mean(reference_scores)) if len(reference_scores) else 0.0
            )
        },
    )


class ModelRegistryService:
    """CRUD and lifecycle transitions for models and their versions."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ---------------------------------------------------------------- models
    def ensure_model(
        self,
        *,
        code: str,
        name: str,
        model_kind: ModelKind | str,
        organization_id: uuid.UUID | None = None,
        task: str = "classification",
        description: str | None = None,
    ) -> AIModel:
        existing = self.session.execute(
            select(AIModel).where(
                AIModel.code == code,
                AIModel.organization_id.is_(organization_id)
                if organization_id is None
                else AIModel.organization_id == organization_id,
            )
        ).scalar_one_or_none()

        if existing is not None:
            return existing

        model = AIModel(
            organization_id=organization_id,
            code=code,
            name=name,
            description=description,
            model_kind=(
                model_kind.value if isinstance(model_kind, ModelKind) else model_kind
            ),
            task=task,
            is_active=True,
        )

        self.session.add(model)
        self.session.flush()
        return model

    def get_model(self, model_id: uuid.UUID) -> AIModel:
        model = self.session.get(AIModel, model_id)

        if model is None:
            raise NotFoundError(f"model {model_id} not found")

        return model

    def find_model(
        self,
        code: str,
        organization_id: uuid.UUID | None = None,
    ) -> AIModel | None:
        conditions = [AIModel.code == code]

        conditions.append(
            AIModel.organization_id.is_(None)
            if organization_id is None
            else AIModel.organization_id == organization_id
        )

        return self.session.execute(
            select(AIModel).where(*conditions)
        ).scalar_one_or_none()

    def list_models(
        self,
        *,
        organization_id: uuid.UUID | None = None,
        limit: int = 50,
    ) -> list[AIModel]:
        conditions = []

        if organization_id is not None:
            conditions.append(
                (AIModel.organization_id == organization_id)
                | (AIModel.organization_id.is_(None))
            )

        return list(
            self.session.execute(
                select(AIModel)
                .where(*conditions)
                .order_by(AIModel.code)
                .limit(limit)
            ).scalars()
        )

    # --------------------------------------------------------------- versions
    def register_version(
        self,
        *,
        model: AIModel,
        algorithm: str,
        artifact_path: str,
        artifact_sha256: str | None = None,
        feature_names: list[str] | None = None,
        hyperparameters: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
        dataset_version_id: uuid.UUID | None = None,
        training_rows: int | None = None,
        training_seed: int | None = None,
        library_versions: dict[str, str] | None = None,
        status: ModelStatus = ModelStatus.DEVELOPMENT,
        notes: str | None = None,
    ) -> AIModelVersion:
        current = self.session.execute(
            select(AIModelVersion)
            .where(AIModelVersion.model_id == model.id)
            .order_by(AIModelVersion.version.desc())
            .limit(1)
        ).scalar_one_or_none()

        next_version = (current.version + 1) if current else 1

        version = AIModelVersion(
            model_id=model.id,
            organization_id=model.organization_id,
            version=next_version,
            algorithm=algorithm,
            status=status.value if isinstance(status, ModelStatus) else status,
            dataset_version_id=dataset_version_id,
            artifact_path=artifact_path,
            artifact_sha256=artifact_sha256,
            feature_names=feature_names,
            hyperparameters=hyperparameters,
            metrics=metrics,
            trained_at=datetime.now(UTC),
            training_rows=training_rows,
            training_seed=training_seed,
            library_versions=library_versions,
            notes=notes,
        )

        self.session.add(version)
        self.session.flush()
        return version

    def get_version(self, version_id: uuid.UUID) -> AIModelVersion:
        version = self.session.get(AIModelVersion, version_id)

        if version is None:
            raise NotFoundError(f"model version {version_id} not found")

        return version

    def versions(self, model_id: uuid.UUID) -> list[AIModelVersion]:
        return list(
            self.session.execute(
                select(AIModelVersion)
                .where(AIModelVersion.model_id == model_id)
                .order_by(AIModelVersion.version.desc())
            ).scalars()
        )

    # ------------------------------------------------------------- lifecycle
    def validate(self, version_id: uuid.UUID) -> AIModelVersion:
        """DEVELOPMENT → VALIDATED, gated on the model's quality thresholds."""
        version = self.get_version(version_id)

        if version.status not in (
            ModelStatus.DEVELOPMENT.value,
            ModelStatus.ARCHIVED.value,
        ):
            raise ConflictError(
                f"cannot validate a version in status {version.status}",
                code="invalid_model_transition",
            )

        model = self.get_model(version.model_id)
        metrics_payload = version.metrics or {}
        gates = QUALITY_GATES.get(model.model_kind, {})
        failures: list[str] = []

        for metric, minimum in gates.items():
            value = metrics_payload.get(metric)

            if value is None:
                failures.append(f"{metric} is missing")
                continue

            if metric == "smape":
                if float(value) > minimum:
                    failures.append(f"{metric}={value} exceeds the {minimum} limit")
            elif float(value) < minimum:
                failures.append(f"{metric}={value} is below the {minimum} minimum")

        if failures:
            raise ValidationError(
                "model does not meet the quality gates for validation",
                code="quality_gate_failed",
                details={"failures": failures},
            )

        version.status = ModelStatus.VALIDATED.value
        version.validated_at = datetime.now(UTC)
        self.session.flush()
        return version

    def approve(
        self,
        version_id: uuid.UUID,
        *,
        approved_by: uuid.UUID | None = None,
        note: str | None = None,
    ) -> AIModelVersion:
        """VALIDATED → APPROVED. Requires validation first, always."""
        version = self.get_version(version_id)

        if version.status != ModelStatus.VALIDATED.value:
            raise ConflictError(
                "only a VALIDATED version can be approved; run validation first",
                code="model_not_validated",
                details={"status": version.status},
            )

        version.status = ModelStatus.APPROVED.value
        version.approved_at = datetime.now(UTC)
        version.approved_by = approved_by

        if note:
            version.notes = note[:1000]

        self.session.flush()
        return version

    def activate(self, version_id: uuid.UUID) -> AIModelVersion:
        """APPROVED → ACTIVE, demoting any previously serving version of the model."""
        version = self.get_version(version_id)

        if version.status != ModelStatus.APPROVED.value:
            raise ConflictError(
                "only an APPROVED version can be activated",
                code="model_not_approved",
                details={"status": version.status},
            )

        previous = self.session.execute(
            select(AIModelVersion).where(
                AIModelVersion.model_id == version.model_id,
                AIModelVersion.is_serving.is_(True),
            )
        ).scalars()

        for old in previous:
            old.is_serving = False

            if old.status == ModelStatus.ACTIVE.value:
                old.status = ModelStatus.DEPRECATED.value
                old.deprecated_at = datetime.now(UTC)

        version.status = ModelStatus.ACTIVE.value
        version.is_serving = True
        version.activated_at = datetime.now(UTC)

        self.session.flush()

        model = self.get_model(version.model_id)
        metrics.ai_model_version_active.labels(model=model.code).set(version.version)

        return version

    def deprecate(
        self,
        version_id: uuid.UUID,
        *,
        note: str | None = None,
    ) -> AIModelVersion:
        version = self.get_version(version_id)

        if version.status == ModelStatus.ARCHIVED.value:
            raise ConflictError("version is already archived", code="model_archived")

        version.is_serving = False
        version.status = ModelStatus.DEPRECATED.value
        version.deprecated_at = datetime.now(UTC)

        if note:
            version.notes = note[:1000]

        self.session.flush()
        return version

    # ------------------------------------------------------------ evaluations
    def record_evaluation(
        self,
        *,
        version_id: uuid.UUID,
        metrics: dict[str, Any],
        split: str = "test",
        baseline_metrics: dict[str, Any] | None = None,
        confusion_matrix_payload: dict[str, Any] | None = None,
        sample_count: int | None = None,
        dataset_version_id: uuid.UUID | None = None,
        status: EvaluationStatus = EvaluationStatus.COMPLETED,
        notes: str | None = None,
    ) -> AIEvaluation:
        version = self.get_version(version_id)

        evaluation = AIEvaluation(
            organization_id=version.organization_id,
            model_version_id=version.id,
            dataset_version_id=dataset_version_id or version.dataset_version_id,
            split=split,
            status=status.value if isinstance(status, EvaluationStatus) else status,
            metrics=metrics,
            baseline_metrics=baseline_metrics,
            confusion_matrix=confusion_matrix_payload,
            sample_count=sample_count,
            evaluated_at=datetime.now(UTC),
            notes=notes,
        )

        self.session.add(evaluation)
        self.session.flush()
        return evaluation

    def latest_evaluation(self, version_id: uuid.UUID) -> AIEvaluation | None:
        return self.session.execute(
            select(AIEvaluation)
            .where(AIEvaluation.model_version_id == version_id)
            .order_by(AIEvaluation.evaluated_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    # --------------------------------------------------------- training runs
    def start_training_run(
        self,
        *,
        model_id: uuid.UUID | None,
        algorithm: str,
        dataset_version_id: uuid.UUID | None = None,
        seed: int | None = None,
        hyperparameters: dict[str, Any] | None = None,
        triggered_by: uuid.UUID | None = None,
    ) -> AITrainingRun:
        run = AITrainingRun(
            organization_id=None,
            model_id=model_id,
            dataset_version_id=dataset_version_id,
            algorithm=algorithm,
            status="RUNNING",
            seed=seed,
            hyperparameters=hyperparameters,
            started_at=datetime.now(UTC),
            triggered_by=triggered_by,
        )

        self.session.add(run)
        self.session.flush()
        return run

    def finish_training_run(
        self,
        run: AITrainingRun,
        *,
        metrics: dict[str, Any],
        row_count: int,
        feature_count: int,
        model_version_id: uuid.UUID | None = None,
        error: str | None = None,
        mlflow_run_id: str | None = None,
    ) -> AITrainingRun:
        run.finished_at = datetime.now(UTC)

        if run.started_at is not None:
            run.duration_seconds = Decimal(
                str(round((run.finished_at - run.started_at).total_seconds(), 3))
            )

        run.metrics = metrics
        run.row_count = row_count
        run.feature_count = feature_count
        run.model_version_id = model_version_id
        run.mlflow_run_id = mlflow_run_id
        run.status = "FAILED" if error else "COMPLETED"
        run.error_message = error[:1000] if error else None

        self.session.flush()
        return run

    # ---------------------------------------------------------------- drift
    def record_drift(
        self,
        *,
        drift: DriftResult,
        model_version_id: uuid.UUID | None = None,
        organization_id: uuid.UUID | None = None,
    ) -> AIDriftEvent:
        event = AIDriftEvent(
            organization_id=organization_id,
            model_version_id=model_version_id,
            drift_kind=drift.drift_kind,
            feature_name=drift.feature_name,
            statistic=drift.statistic,
            value=Decimal(str(round(drift.value, 6))),
            threshold=Decimal(str(drift.threshold)),
            is_significant=drift.is_significant,
            severity=drift.severity,
            details=drift.details,
            detected_at=datetime.now(UTC),
        )

        self.session.add(event)
        self.session.flush()

        if drift.is_significant:
            metrics.ai_model_drift_events_total.labels(
                kind=drift.drift_kind,
                significant="true",
            ).inc()

        return event

    def recent_drift(
        self,
        *,
        model_version_id: uuid.UUID | None = None,
        limit: int = 50,
    ) -> list[AIDriftEvent]:
        conditions = []

        if model_version_id is not None:
            conditions.append(AIDriftEvent.model_version_id == model_version_id)

        return list(
            self.session.execute(
                select(AIDriftEvent)
                .where(*conditions)
                .order_by(AIDriftEvent.detected_at.desc())
                .limit(limit)
            ).scalars()
        )

    # -------------------------------------------------------------- datasets
    def register_dataset(
        self,
        *,
        name: str,
        version: str,
        generator: str,
        row_count: int,
        seed: int | None = None,
        feature_version: str = "1.0.0",
        label_distribution: dict[str, int] | None = None,
        scenario_distribution: dict[str, int] | None = None,
        checksum: str | None = None,
        path: str | None = None,
        schema_payload: dict[str, Any] | None = None,
        notes: str | None = None,
    ) -> AIDatasetVersion:
        existing = self.session.execute(
            select(AIDatasetVersion).where(
                AIDatasetVersion.name == name,
                AIDatasetVersion.version == version,
            )
        ).scalar_one_or_none()

        if existing is not None:
            return existing

        dataset = AIDatasetVersion(
            name=name,
            version=version,
            generator=generator,
            seed=seed,
            row_count=row_count,
            feature_version=feature_version,
            schema_json=schema_payload,
            label_distribution=label_distribution,
            scenario_distribution=scenario_distribution,
            checksum=checksum,
            path=path,
            is_synthetic=True,
            notes=notes,
        )

        self.session.add(dataset)
        self.session.flush()
        return dataset

    def get_dataset(self, dataset_id: uuid.UUID) -> AIDatasetVersion:
        dataset = self.session.get(AIDatasetVersion, dataset_id)

        if dataset is None:
            raise NotFoundError(f"dataset version {dataset_id} not found")

        return dataset


@dataclass(slots=True)
class MlflowStatus:
    enabled: bool
    available: bool
    tracking_uri: str
    experiment: str
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "available": self.available,
            "tracking_uri": self.tracking_uri,
            "experiment": self.experiment,
            "detail": self.detail,
        }


class MlflowTracker:
    """Optional MLflow integration. Never required, never blocking."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def status(self) -> MlflowStatus:
        """Report whether MLflow is genuinely usable."""
        if not self.settings.ai_mlflow_enabled:
            return MlflowStatus(
                enabled=False,
                available=False,
                tracking_uri=self.settings.ai_mlflow_tracking_uri,
                experiment=self.settings.ai_mlflow_experiment,
                detail="MLflow tracking is disabled (ai_mlflow_enabled=false).",
            )

        try:
            import mlflow  # noqa: F401
        except Exception as exc:
            return MlflowStatus(
                enabled=True,
                available=False,
                tracking_uri=self.settings.ai_mlflow_tracking_uri,
                experiment=self.settings.ai_mlflow_experiment,
                detail=f"MLflow import failed: {type(exc).__name__}",
            )

        uri = self.settings.ai_mlflow_tracking_uri
        reachable, probe_detail = self._probe_tracking_uri(uri)

        return MlflowStatus(
            enabled=True,
            available=reachable,
            tracking_uri=uri,
            experiment=self.settings.ai_mlflow_experiment,
            detail=(
                "MLflow is importable and the tracking server responded."
                if reachable
                else f"MLflow is importable but the tracking server is unreachable: {probe_detail}"
            ),
        )

    @staticmethod
    def _probe_tracking_uri(uri: str) -> tuple[bool, str]:
        """Check MLflow tracking URI reachability without unsafe URL opening.

        Supported backends:
        - file: local filesystem paths
        - http: HTTP health endpoint
        - https: HTTPS health endpoint

        Network connections use a short timeout and do not follow redirects.
        Unsupported schemes and malformed URLs are rejected.
        """
        connection: http.client.HTTPConnection | http.client.HTTPSConnection | None = None

        try:
            parsed = urlsplit(uri)

            if parsed.scheme == "file":
                if parsed.netloc not in ("", "localhost"):
                    return False, "remote file URI hosts are not supported"

                if not parsed.path:
                    return False, "file tracking path is missing"

                path = Path(parsed.path)
                return path.exists(), (
                    "directory exists" if path.exists() else "directory does not exist"
                )

            if parsed.scheme not in {"http", "https"}:
                return False, "unsupported tracking URI scheme"

            if not parsed.hostname:
                return False, "tracking URI hostname is missing"

            if parsed.username is not None or parsed.password is not None:
                return False, "credentials in tracking URI are not allowed"

            if parsed.query or parsed.fragment:
                return False, "tracking URI query and fragment are not allowed"

            port = parsed.port

            if parsed.scheme == "https":
                connection = http.client.HTTPSConnection(
                    parsed.hostname,
                    port=port,
                    timeout=3.0,
                )
            else:
                connection = http.client.HTTPConnection(
                    parsed.hostname,
                    port=port,
                    timeout=3.0,
                )

            health_path = f"{parsed.path.rstrip('/')}/health"

            if not health_path.startswith("/"):
                health_path = f"/{health_path}"

            connection.request(
                "GET",
                health_path,
                headers={"Connection": "close"},
            )

            response = connection.getresponse()
            status = response.status

            return status < 500, f"HTTP {status}"

        except (ValueError, OSError, http.client.HTTPException) as exc:
            return False, type(exc).__name__

        except Exception as exc:
            return False, type(exc).__name__

        finally:
            if connection is not None:
                connection.close()

    def log_training(
        self,
        *,
        run_name: str,
        parameters: dict[str, Any],
        metrics_payload: dict[str, float],
        artifacts: list[Path] | None = None,
    ) -> str | None:
        """Log a run. Returns the MLflow run id, or ``None`` when unavailable."""
        status = self.status()

        if not (status.enabled and status.available):
            return None

        try:
            import mlflow

            mlflow.set_tracking_uri(self.settings.ai_mlflow_tracking_uri)
            mlflow.set_experiment(self.settings.ai_mlflow_experiment)

            with mlflow.start_run(run_name=run_name) as run:
                mlflow.log_params({key: str(value) for key, value in parameters.items()})

                mlflow.log_metrics(
                    {
                        key: float(value)
                        for key, value in metrics_payload.items()
                        if _is_number(value)
                    }
                )

                for artifact in artifacts or []:
                    if artifact.exists():
                        mlflow.log_artifact(str(artifact))

                return run.info.run_id

        except Exception as exc:
            logger.warning("mlflow.log_failed", error=str(exc)[:200])
            return None


def _is_number(value: Any) -> bool:
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False


__all__ = [
    "QUALITY_GATES",
    "DriftResult",
    "MlflowStatus",
    "MlflowTracker",
    "ModelRegistryService",
    "detect_feature_drift",
    "detect_prediction_drift",
    "population_stability_index",
    "severity_from_psi",
]
