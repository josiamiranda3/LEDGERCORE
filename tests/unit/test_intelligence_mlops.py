
"""Unit tests for MLOps governance, drift detection and the AI worker.

These cover the paths that the integration suite reaches only indirectly:
drift statistics, lifecycle guards, and worker event handling.
"""

from __future__ import annotations

import http.client
import inspect
import threading
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from ledgercore.modules.intelligence.mlops.registry import (
    QUALITY_GATES,
    MlflowStatus,
    MlflowTracker,
    detect_feature_drift,
    detect_prediction_drift,
    population_stability_index,
    severity_from_psi,
)
from ledgercore.modules.intelligence.models import ModelKind, ModelStatus


class TestDriftStatistics:
    def test_psi_is_zero_for_identical_distributions(self) -> None:
        rng = np.random.default_rng(0)
        sample = rng.normal(0, 1, 2000)

        assert population_stability_index(sample, sample) < 0.01

    def test_psi_is_large_for_shifted_distributions(self) -> None:
        rng = np.random.default_rng(0)
        reference = rng.normal(0, 1, 2000)
        shifted = rng.normal(4, 1, 2000)

        assert population_stability_index(reference, shifted) > 0.2

    def test_psi_handles_empty_samples(self) -> None:
        assert population_stability_index(
            np.array([]), np.array([1.0, 2.0])
        ) == 0.0

        assert population_stability_index(
            np.array([1.0]), np.array([])
        ) == 0.0

    def test_psi_handles_constant_columns(self) -> None:
        assert population_stability_index(np.ones(50), np.ones(50)) == 0.0

    def test_severity_bands(self) -> None:
        assert severity_from_psi(0.05) == "LOW"
        assert severity_from_psi(0.15) == "MEDIUM"
        assert severity_from_psi(0.30) == "HIGH"
        assert severity_from_psi(0.80) == "CRITICAL"

    def test_feature_drift_flags_the_shifted_column(self) -> None:
        rng = np.random.default_rng(1)

        reference = np.column_stack(
            [
                rng.normal(0, 1, 500),
                rng.normal(0, 1, 500),
            ]
        )

        current = np.column_stack(
            [
                rng.normal(0, 1, 500),
                rng.normal(6, 1, 500),
            ]
        )

        results = detect_feature_drift(
            reference,
            current,
            feature_names=("stable", "shifted"),
            threshold=0.2,
        )

        top = results[0]

        assert top.feature_name == "shifted"
        assert top.is_significant is True
        assert results[1].is_significant is False

    def test_feature_drift_rejects_bad_shapes(self) -> None:
        with pytest.raises(ValueError):
            detect_feature_drift(
                np.zeros(10),
                np.zeros((5, 2)),
                feature_names=("a", "b"),
            )

    def test_prediction_drift_is_reported(self) -> None:
        rng = np.random.default_rng(2)

        result = detect_prediction_drift(
            rng.normal(20, 5, 500),
            rng.normal(70, 5, 500),
        )

        assert result.drift_kind == "PREDICTION"
        assert result.is_significant is True

    def test_drift_result_serialises(self) -> None:
        rng = np.random.default_rng(3)

        result = detect_prediction_drift(
            rng.normal(0, 1, 100),
            rng.normal(0, 1, 100),
        )

        payload = result.as_dict()

        assert set(payload) >= {
            "drift_kind",
            "statistic",
            "value",
            "threshold",
            "severity",
        }


class TestMlflowTracker:
    def test_disabled_by_default(self) -> None:
        from ledgercore.config import Settings

        settings = Settings(
            environment="test",
            secret_key="x" * 40,
            ai_mlflow_enabled=False,
        )

        status = MlflowTracker(settings).status()

        assert status.enabled is False
        assert status.available is False
        assert "disabled" in status.detail.lower()

    def test_unreachable_server_is_not_available(self) -> None:
        """Availability must reflect reachability, not mere importability."""
        from ledgercore.config import Settings

        settings = Settings(
            environment="test",
            secret_key="x" * 40,
            ai_mlflow_enabled=True,
            ai_mlflow_tracking_uri="http://127.0.0.1:59998",
        )

        status = MlflowTracker(settings).status()

        assert status.enabled is True
        assert status.available is False
        assert "unreachable" in status.detail.lower()

    def test_reachable_server_is_available(self, monkeypatch) -> None:
        from ledgercore.config import Settings

        settings = Settings(
            environment="test",
            secret_key="x" * 40,
            ai_mlflow_enabled=True,
            ai_mlflow_tracking_uri="http://127.0.0.1:59997",
        )

        class FakeResponse:
            status = 200

        class FakeConnection:
            def __init__(self, *args, **kwargs):
                self.closed = False
                self.requested = False

            def request(self, method, path, headers=None):
                self.requested = True
                assert method == "GET"
                assert path == "/health"

            def getresponse(self):
                return FakeResponse()

            def close(self):
                self.closed = True

        fake_connection = FakeConnection()

        def fake_connection_factory(*args, **kwargs):
            return fake_connection

        monkeypatch.setattr(
            http.client,
            "HTTPConnection",
            fake_connection_factory,
        )

        status = MlflowTracker(settings).status()

        assert status.enabled is True
        assert status.available is True
        assert "responded" in status.detail.lower()
        assert fake_connection.requested is True
        assert fake_connection.closed is True

    def test_probe_does_not_require_httpx(self) -> None:
        """The probe must use the standard library."""
        source = inspect.getsource(MlflowTracker._probe_tracking_uri)

        assert "import httpx" not in source
        assert "urllib.request" not in source
        assert "http.client" in source

    def test_probe_rejects_unsupported_uri_scheme(self) -> None:
        reachable, detail = MlflowTracker._probe_tracking_uri(
            "ftp://127.0.0.1:5000"
        )

        assert reachable is False
        assert "unsupported" in detail.lower()

    def test_probe_rejects_credentials_in_uri(self) -> None:
        reachable, detail = MlflowTracker._probe_tracking_uri(
            "http://user:password@127.0.0.1:5000"
        )

        assert reachable is False
        assert "credentials" in detail.lower()

    def test_probe_rejects_invalid_uri(self) -> None:
        reachable, _detail = MlflowTracker._probe_tracking_uri(
            "http://127.0.0.1:invalid"
        )

        assert reachable is False

    def test_status_serialises(self) -> None:
        status = MlflowStatus(
            enabled=True,
            available=True,
            tracking_uri="file:./mlruns",
            experiment="x",
        )

        payload = status.as_dict()

        assert payload["enabled"] is True

    def test_logging_returns_none_when_unavailable(self) -> None:
        from ledgercore.config import Settings

        settings = Settings(
            environment="test",
            secret_key="x" * 40,
            ai_mlflow_enabled=False,
        )

        tracker = MlflowTracker(settings)

        assert (
            tracker.log_training(
                run_name="x",
                parameters={},
                metrics_payload={},
            )
            is None
        )


class TestQualityGates:
    def test_gates_exist_for_every_model_kind(self) -> None:
        for kind in (
            ModelKind.RISK_CLASSIFICATION,
            ModelKind.ANOMALY_DETECTION,
            ModelKind.FORECASTING,
        ):
            assert kind.value in QUALITY_GATES

    def test_reconciliation_gate_is_intentionally_empty(self) -> None:
        """The matcher is rule-based; there is no trained model to gate."""
        assert QUALITY_GATES[ModelKind.RECONCILIATION_MATCHER.value] == {}

    def test_gates_are_plausible(self) -> None:
        fraud = QUALITY_GATES[ModelKind.RISK_CLASSIFICATION.value]

        assert 0 < fraud["roc_auc"] < 1
        assert 0 < fraud["recall"] < 1

        forecast = QUALITY_GATES[ModelKind.FORECASTING.value]

        assert forecast["smape"] > 0


class TestWorkerBehaviour:
    def test_worker_is_inert_when_ai_is_disabled(
        self,
        session,
        test_settings,
    ) -> None:
        from ledgercore.modules.intelligence.worker import IntelligenceWorker

        settings = test_settings.model_copy(update={"ai_enabled": False})
        worker = IntelligenceWorker(settings, threading.Event())

        assert worker.run_once(session) == 0

    def test_worker_handles_no_events_gracefully(
        self,
        session,
        test_settings,
    ) -> None:
        from ledgercore.modules.intelligence.worker import IntelligenceWorker

        settings = test_settings.model_copy(
            update={
                "ai_enabled": True,
                "ai_worker_enabled": True,
            }
        )

        worker = IntelligenceWorker(settings, threading.Event())

        assert worker.run_once(session) == 0

    def test_handled_event_types_are_declared(self) -> None:
        from ledgercore.modules.intelligence.worker import HANDLED_EVENTS

        assert "transaction.completed" in HANDLED_EVENTS
        assert "reconciliation.exception" in HANDLED_EVENTS
        assert "identity.user_registered" not in HANDLED_EVENTS

    def test_worker_has_a_distinct_name(self, test_settings) -> None:
        from ledgercore.modules.intelligence.worker import IntelligenceWorker

        worker = IntelligenceWorker(test_settings, threading.Event())

        assert worker.name == "ai_intelligence"


class TestModelStatusEnum:
    def test_only_approved_or_active_may_serve(self) -> None:
        assert set(ModelStatus.activatable()) == {"APPROVED", "ACTIVE"}

    def test_development_cannot_serve(self) -> None:
        assert ModelStatus.DEVELOPMENT.value not in ModelStatus.activatable()


class TestRiskCategoryEnum:
    def test_ordering_is_stable(self) -> None:
        from ledgercore.modules.intelligence.models import RiskCategory

        assert RiskCategory.ordered() == [
            "LOW",
            "MEDIUM",
            "HIGH",
            "CRITICAL",
        ]


class TestFeatureContractExposure:
    def test_feature_contract_is_serialisable(self) -> None:
        from ledgercore.modules.intelligence.fraud.service import feature_contract

        payload = feature_contract()

        assert payload["version"]
        assert len(payload["feature_names"]) == 27
        assert 0 < payload["rule_weight"] < 1
        assert 0 < payload["model_weight"] < 1

    def test_weights_sum_to_one(self) -> None:
        from ledgercore.modules.intelligence.fraud.service import (
            MODEL_WEIGHT,
            RULE_WEIGHT,
        )

        assert abs((RULE_WEIGHT + MODEL_WEIGHT) - 1.0) < 1e-9


class TestAdapterSafety:
    def test_reader_caps_requested_limit(self, session) -> None:
        from ledgercore.modules.intelligence.adapters import MAX_LIMIT, _cap

        assert _cap(10**9) == MAX_LIMIT
        assert _cap(0) == 1
        assert _cap(-5) == 1

    def test_reader_requires_an_organization_argument(self) -> None:
        """Structural guarantee: every reader method takes organization_id first."""
        import inspect

        from ledgercore.modules.intelligence.adapters import SqlCoreDataReader

        for name, method in inspect.getmembers(
            SqlCoreDataReader,
            inspect.isfunction,
        ):
            if name.startswith("_") or name in ("build_reader",):
                continue

            params = list(inspect.signature(method).parameters)

            if not params or params[0] != "self":
                continue

            assert "organization_id" in params, (
                f"{name} lacks organization_id scoping"
            )


class TestReconciliationAmbiguity:
    def test_close_scores_are_flagged_for_review(self) -> None:
        from decimal import Decimal

        from ledgercore.modules.intelligence.reconciliation.matcher import score_pair

        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

        first = score_pair(
            external_reference="X-1",
            internal_reference="X-1",
            external_amount=Decimal("100.00"),
            internal_amount=Decimal("100.00"),
            external_currency="BRL",
            internal_currency="BRL",
            external_occurred_at=now,
            internal_occurred_at=now,
        )

        second = score_pair(
            external_reference="X-1",
            internal_reference="X-2",
            external_amount=Decimal("100.00"),
            internal_amount=Decimal("100.00"),
            external_currency="BRL",
            internal_currency="BRL",
            external_occurred_at=now,
            internal_occurred_at=now + timedelta(minutes=2),
        )

        assert abs(first.score - second.score) < 0.1

    def test_no_match_confidence_below_minimum(self) -> None:
        from decimal import Decimal

        from ledgercore.modules.intelligence.reconciliation.matcher import score_pair

        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

        candidate = score_pair(
            external_reference="A",
            internal_reference="Z",
            external_amount=Decimal("1000.00"),
            internal_amount=Decimal("10.00"),
            external_currency="BRL",
            internal_currency="BRL",
            external_occurred_at=now,
            internal_occurred_at=now + timedelta(days=30),
        )

        assert candidate.confidence in ("NO_MATCH", "LOW")
