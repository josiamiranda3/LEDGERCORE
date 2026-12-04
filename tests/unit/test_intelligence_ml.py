"""Unit tests for ML training, evaluation, explainability and forecasting.

These assert *methodological correctness* (reproducibility, baseline comparison,
metric sanity, graceful degradation), never an artificially high score.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from ledgercore.modules.intelligence.data.synthetic import (
    SplitStrategy,
    generate_dataset,
    split_dataset,
)
from ledgercore.modules.intelligence.explainability.shap_service import (
    CAUSALITY_CAVEAT,
    ShapExplainer,
    build_narrative,
    confidence_from_history,
    rules_narrative,
)
from ledgercore.modules.intelligence.features.engineering import FEATURE_NAMES, rows_to_matrix
from ledgercore.modules.intelligence.forecasting.service import (
    backtest,
    exponential_smoothing_forecast,
    mae,
    mape,
    moving_average_forecast,
    prediction_interval,
    rmse,
    smape,
)
from ledgercore.modules.intelligence.fraud.rules import (
    RULE_CATALOG,
    RuleThresholds,
    evaluate_rules,
    rules_score,
)
from ledgercore.modules.intelligence.training.pipeline import (
    anomaly_metrics,
    baseline_metrics,
    category_from_score,
    classification_metrics,
    load_model,
    score_to_int,
    train_isolation_forest,
    train_random_forest,
)


@pytest.fixture(scope="module")
def dataset():
    return generate_dataset(seed=101, n_entities=80, days=80)


@pytest.fixture(scope="module")
def matrices(dataset):
    split = split_dataset(dataset.rows, strategy=SplitStrategy.ENTITY)
    X_train = rows_to_matrix(split.train)
    y_train = np.asarray([int(r["is_fraud"]) for r in split.train], dtype=int)
    X_test = rows_to_matrix(split.test)
    y_test = np.asarray([int(r["is_fraud"]) for r in split.test], dtype=int)
    y_anomaly = np.asarray([int(r["is_anomaly"]) for r in split.test], dtype=int)
    return X_train, y_train, X_test, y_test, y_anomaly


@pytest.fixture(scope="module")
def trained_model(matrices, tmp_path_factory):
    X_train, y_train, _, _, _ = matrices
    output = tmp_path_factory.mktemp("models")
    pipeline, result = train_random_forest(
        X_train, y_train, output_dir=output, seed=42, n_estimators=60
    )
    return pipeline, result


# --------------------------------------------------------------------- rules
class TestDeterministicRules:
    def test_catalog_is_documented(self) -> None:
        assert len(RULE_CATALOG) >= 10
        for rule in RULE_CATALOG:
            assert rule.description
            assert 0 < rule.weight <= 100

    def test_no_hits_for_a_boring_transaction(self) -> None:
        features = dict.fromkeys(FEATURE_NAMES, 0.0)
        features.update(
            {
                "amount": 50.0,
                "amount_to_baseline_ratio": 1.0,
                "zscore_amount": 0.5,
                "velocity_1h": 1.0,
                "velocity_24h": 3.0,
                "hour_of_day": 14.0,
                "history_size": 20.0,
                "minutes_since_previous": 120.0,
            }
        )
        assert evaluate_rules(features) == []

    def test_structuring_is_critical(self) -> None:
        features = dict.fromkeys(FEATURE_NAMES, 0.0)
        features.update({"is_just_below_threshold": 1.0, "amount": 4995.0})
        hits = evaluate_rules(features)
        assert any(hit.code == "STRUCTURING_PATTERN" for hit in hits)
        assert any(hit.severity == "CRITICAL" for hit in hits)

    def test_velocity_burst_detected(self) -> None:
        features = dict.fromkeys(FEATURE_NAMES, 0.0)
        features.update({"velocity_1h": 10.0})
        assert any(hit.code == "VELOCITY_BURST" for hit in evaluate_rules(features))

    def test_missing_values_never_trigger_rules(self) -> None:
        """A rule must not fire because data is absent."""
        features = dict.fromkeys(FEATURE_NAMES, -1.0)
        hits = evaluate_rules(features)
        codes = {hit.code for hit in hits}
        assert "AMOUNT_ABOVE_HISTORY" not in codes
        assert "AMOUNT_ZSCORE_HIGH" not in codes

    def test_thresholds_are_configurable(self) -> None:
        features = dict.fromkeys(FEATURE_NAMES, 0.0)
        # A realistic baseline so unrelated rules (e.g. rapid repeat) stay quiet.
        features.update({"velocity_1h": 4.0, "minutes_since_previous": 90.0, "hour_of_day": 14.0})
        assert not evaluate_rules(features, thresholds=RuleThresholds(velocity_1h_burst=6))
        assert evaluate_rules(features, thresholds=RuleThresholds(velocity_1h_burst=3))

    def test_score_is_capped(self) -> None:
        features = dict.fromkeys(FEATURE_NAMES, 0.0)
        features.update(
            {
                "amount": 100000.0,
                "amount_to_baseline_ratio": 20.0,
                "zscore_amount": 9.0,
                "velocity_1h": 20.0,
                "velocity_24h": 50.0,
                "is_just_below_threshold": 1.0,
                "is_round_amount": 1.0,
                "historical_failure_rate": 0.9,
                "account_age_days": 1.0,
                "historical_anomaly_count": 9.0,
            }
        )
        assert rules_score(evaluate_rules(features)) == 100


# ------------------------------------------------------------------ training
class TestTraining:
    def test_training_is_reproducible(self, matrices, tmp_path) -> None:
        X_train, y_train, _, _, _ = matrices
        first, _ = train_random_forest(
            X_train, y_train, output_dir=tmp_path / "a", seed=7, n_estimators=30
        )
        second, _ = train_random_forest(
            X_train, y_train, output_dir=tmp_path / "b", seed=7, n_estimators=30
        )
        sample = X_train[:25]
        assert np.allclose(first.predict_proba(sample), second.predict_proba(sample))

    def test_different_seeds_produce_different_models(self, matrices, tmp_path) -> None:
        X_train, y_train, _, _, _ = matrices
        first, _ = train_random_forest(
            X_train, y_train, output_dir=tmp_path / "a", seed=1, n_estimators=20
        )
        second, _ = train_random_forest(
            X_train, y_train, output_dir=tmp_path / "b", seed=999, n_estimators=20
        )
        sample = X_train[:50]
        assert not np.allclose(first.predict_proba(sample), second.predict_proba(sample))

    def test_artifact_and_sidecar_are_written(self, trained_model) -> None:
        _, result = trained_model
        artifact = Path(result.artifact_path)
        assert artifact.exists()
        sidecar = artifact.with_suffix(".json")
        assert sidecar.exists()
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        assert payload["feature_names"] == list(FEATURE_NAMES)
        assert payload["artifact_sha256"] == result.artifact_sha256
        assert payload["seed"] == 42

    def test_model_beats_the_trivial_baseline(self, trained_model, matrices) -> None:
        """A model that only predicts 'legitimate' must not outperform it."""
        pipeline, _ = trained_model
        _, _, X_test, y_test, _ = matrices
        probabilities = pipeline.predict_proba(X_test)[:, 1]
        predictions = (probabilities >= 0.5).astype(int)
        model = classification_metrics(y_test, predictions, probabilities)
        baseline = baseline_metrics(y_test)
        assert model["roc_auc"] > 0.5
        assert model["f1"] > baseline["f1"]
        assert model["recall"] > baseline["recall"]

    def test_training_refuses_degenerate_input(self, matrices, tmp_path) -> None:
        X_train, _, _, _, _ = matrices
        with pytest.raises(ValueError):
            train_random_forest(X_train[:10], np.zeros(10, dtype=int), output_dir=tmp_path)
        single_class = np.zeros(len(X_train), dtype=int)
        with pytest.raises(ValueError):
            train_random_forest(X_train, single_class, output_dir=tmp_path)

    def test_isolation_forest_trains_and_scores(self, matrices, tmp_path) -> None:
        X_train, _, X_test, _, y_anomaly = matrices
        model, result = train_isolation_forest(X_train, output_dir=tmp_path, seed=42)
        scores = -model.decision_function(X_test)
        metrics = anomaly_metrics(y_anomaly, model.predict(X_test), scores, k=200)
        # Precision@K must beat the base rate; this is the metric that matters
        # when an analyst can only review K alerts.
        assert metrics["precision_at_k"] > float(np.mean(y_anomaly))
        assert result.algorithm == "IsolationForest"

    def test_anomaly_metrics_use_descending_score_order(self) -> None:
        y_true = np.array([1, 1, 0, 0, 0, 0, 0, 0])
        scores = np.array([0.9, 0.8, 0.1, 0.2, 0.05, 0.15, 0.0, 0.3])
        metrics = anomaly_metrics(y_true, np.array([-1] * 8), scores, k=2)
        assert metrics["precision_at_k"] == 1.0
        assert metrics["recall_at_k"] == 1.0


# ------------------------------------------------------------------- metrics
class TestMetrics:
    def test_classification_metrics_are_complete(self) -> None:
        y_true = np.array([0, 0, 1, 1])
        y_pred = np.array([0, 1, 1, 1])
        scores = np.array([0.1, 0.6, 0.8, 0.9])
        metrics = classification_metrics(y_true, y_pred, scores)
        for key in (
            "precision",
            "recall",
            "f1",
            "roc_auc",
            "pr_auc",
            "true_positives",
            "false_positives",
            "false_negatives",
            "true_negatives",
            "false_positive_rate",
            "false_negative_rate",
        ):
            assert key in metrics

    def test_confusion_counts_are_consistent(self) -> None:
        y_true = np.array([0, 0, 1, 1, 0])
        y_pred = np.array([0, 1, 1, 0, 0])
        metrics = classification_metrics(y_true, y_pred)
        total = (
            metrics["true_positives"]
            + metrics["false_positives"]
            + metrics["true_negatives"]
            + metrics["false_negatives"]
        )
        assert total == len(y_true)

    def test_score_to_int_bounds(self) -> None:
        assert score_to_int(0.0) == 0
        assert score_to_int(1.0) == 100
        assert score_to_int(float("nan")) == 0
        assert score_to_int(1.5) == 100

    def test_category_mapping(self) -> None:
        assert category_from_score(10) == "LOW"
        assert category_from_score(50) == "MEDIUM"
        assert category_from_score(70) == "HIGH"
        assert category_from_score(95) == "CRITICAL"


# ------------------------------------------------------------ explainability
class TestExplainability:
    def test_local_explanation_has_contributions(self, trained_model, matrices) -> None:
        pipeline, _ = trained_model
        _, _, X_test, _, _ = matrices
        explanation = ShapExplainer(max_features=6).explain(pipeline, X_test[:1])
        assert explanation.method == "SHAP"
        assert explanation.is_reliable is True
        assert 0 < len(explanation.contributions) <= 6
        assert CAUSALITY_CAVEAT in explanation.caveats

    def test_contributions_carry_direction_and_weight(self, trained_model, matrices) -> None:
        pipeline, _ = trained_model
        _, _, X_test, _, _ = matrices
        explanation = ShapExplainer().explain(pipeline, X_test[:1])
        for contribution in explanation.contributions:
            assert contribution.direction in ("increases", "decreases", "neutral")
            assert 0.0 <= contribution.relative_weight <= 1.0
            assert contribution.label

    def test_narrative_never_claims_causation(self, trained_model, matrices) -> None:
        pipeline, _ = trained_model
        _, _, X_test, _, _ = matrices
        explanation = ShapExplainer().explain(pipeline, X_test[:1])
        lowered = explanation.narrative.lower()
        assert "caused" not in lowered
        assert "because of" not in lowered or "influenced" in lowered

    def test_global_importance_is_ordered(self, trained_model, matrices) -> None:
        pipeline, _ = trained_model
        _, _, X_test, _, _ = matrices
        result = ShapExplainer().global_importance(pipeline, X_test[:80])
        assert result["method"] in ("SHAP", "FEATURE_IMPORTANCE")
        values = [item["mean_abs_shap"] for item in result["importance"]]
        assert values == sorted(values, reverse=True)

    def test_degradation_is_declared_not_faked(self) -> None:
        """An unexplainable estimator must say so, not invent attributions."""

        class Opaque:
            def predict(self, matrix):  # pragma: no cover - never called
                return np.zeros(len(matrix))

        explanation = ShapExplainer().explain(Opaque(), np.zeros((1, len(FEATURE_NAMES))))
        assert explanation.is_reliable is False
        assert explanation.method == "NONE"
        assert "fabricated" in explanation.caveats.lower()

    def test_confidence_grows_with_history(self) -> None:
        assert confidence_from_history(0) == 0.0
        assert confidence_from_history(5) < confidence_from_history(50)
        assert confidence_from_history(10_000) <= 1.0

    def test_rules_narrative_lists_hits(self) -> None:
        hits = [{"code": "A", "description": "rule A", "weight": 30}]
        assert "rule A" in rules_narrative(hits)
        assert "No deterministic rule" in rules_narrative([])

    def test_build_narrative_orders_by_impact(self) -> None:
        from ledgercore.modules.intelligence.explainability.shap_service import (
            FeatureContribution,
        )

        contributions = [
            FeatureContribution("a", "feature a", 1.0, 0.1, "increases", 0.1),
            FeatureContribution("b", "feature b", 1.0, 0.9, "increases", 0.9),
        ]
        narrative = build_narrative(contributions)
        assert "feature b" in narrative


# --------------------------------------------------------------- forecasting
class TestForecasting:
    def test_moving_average_is_flat(self) -> None:
        series = np.array([10.0, 20.0, 30.0])
        forecast = moving_average_forecast(series, 4)
        assert np.allclose(forecast, 20.0)

    def test_exponential_smoothing_follows_trend(self) -> None:
        series = np.arange(1.0, 51.0)
        forecast = exponential_smoothing_forecast(series, 5)
        assert forecast[0] > series[-1]
        assert np.all(np.diff(forecast) > 0)

    def test_backtest_respects_chronology(self) -> None:
        rng = np.random.default_rng(0)
        series = 100 + np.arange(90) * 0.5 + rng.normal(0, 5, 90)
        result = backtest(series, horizon=7, folds=3)
        assert result.folds >= 1
        assert result.model_metrics["mae"] >= 0
        assert result.baseline_metrics["mae"] >= 0

    def test_backtest_refuses_without_history(self) -> None:
        result = backtest(np.array([1.0, 2.0]), horizon=7, folds=3, min_train=14)
        assert result.folds == 0

    def test_mae_rmse_smape_are_sane(self) -> None:
        actual = np.array([10.0, 20.0, 30.0])
        predicted = np.array([10.0, 20.0, 30.0])
        assert mae(actual, predicted) == 0.0
        assert rmse(actual, predicted) == 0.0
        assert smape(actual, predicted) == 0.0

    def test_smape_handles_zeros(self) -> None:
        value = smape(np.array([0.0, 5.0]), np.array([1.0, 5.0]))
        assert 0.0 <= value < 200.0

    def test_mape_refuses_when_inappropriate(self) -> None:
        """MAPE divides by the actual value; it is undefined at zero."""
        assert mape(np.array([0.0, 5.0]), np.array([1.0, 5.0])) is None
        assert mape(np.array([10.0, 5.0]), np.array([9.0, 5.0])) is not None

    def test_prediction_interval_widens(self) -> None:
        residuals = np.array([1.0, -1.0, 2.0, -2.0, 0.5, -0.5])
        lower, upper = prediction_interval(residuals, 10)
        assert abs(upper[-1]) > abs(upper[0])
        assert np.allclose(-lower, upper)

    def test_empty_residuals_yield_zero_width(self) -> None:
        lower, upper = prediction_interval(np.array([]), 5)
        assert np.allclose(lower, 0.0)
        assert np.allclose(upper, 0.0)


# ---------------------------------------------------------------- model load
class TestModelLoading:
    def test_load_rejects_missing_artifact(self, tmp_path) -> None:
        with pytest.raises(FileNotFoundError):
            load_model(tmp_path / "nope.joblib")

    def test_load_roundtrip_preserves_contract(self, trained_model, matrices) -> None:
        pipeline, result = trained_model
        loaded = load_model(result.artifact_path)
        _, _, X_test, _, _ = matrices
        assert loaded.feature_names == tuple(FEATURE_NAMES)
        assert np.allclose(
            loaded.predict_proba(X_test[:10]), pipeline.predict_proba(X_test[:10])[:, 1]
        )

    def test_load_rejects_a_different_feature_contract(self, trained_model, tmp_path) -> None:
        _, result = trained_model
        source = Path(result.artifact_path)
        copy = tmp_path / "copy.joblib"
        copy.write_bytes(source.read_bytes())
        sidecar = copy.with_suffix(".json")
        payload = json.loads(source.with_suffix(".json").read_text(encoding="utf-8"))
        payload["feature_names"] = payload["feature_names"][:-1]
        sidecar.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ValueError, match="feature contract"):
            load_model(copy)
