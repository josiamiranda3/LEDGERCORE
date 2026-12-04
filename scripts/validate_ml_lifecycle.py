"""Machine-learning lifecycle validation against a real database.

Reproduces every reported metric from scratch and writes the evidence to
``var/ai/ml_validation.json``. Nothing is hard-coded: if a metric differs from the
previously reported value, this script reports the *actual* number.

Usage::

    python scripts/validate_ml_lifecycle.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault(
    "LEDGERCORE_DATABASE_URL",
    "postgresql+psycopg://ledgercore:ledgercore_dev@127.0.0.1:55432/ledgercore",
)
os.environ.setdefault("LEDGERCORE_LOG_LEVEL", "WARNING")
os.environ.setdefault("LEDGERCORE_LOG_JSON", "false")

import numpy as np

from ledgercore.modules.intelligence.data.synthetic import (
    SplitStrategy,
    generate_dataset,
    split_dataset,
    verify_no_leakage,
)
from ledgercore.modules.intelligence.explainability.shap_service import ShapExplainer
from ledgercore.modules.intelligence.features.engineering import (
    FEATURE_NAMES,
    FEATURE_VERSION,
    rows_to_matrix,
)
from ledgercore.modules.intelligence.forecasting.service import (
    backtest,
)
from ledgercore.modules.intelligence.training.pipeline import (
    anomaly_metrics,
    baseline_metrics,
    classification_metrics,
    load_model,
    train_isolation_forest,
    train_random_forest,
)

EVIDENCE: dict[str, object] = {}


def main() -> int:
    out_dir = Path("var/ai/mlcheck")
    out_dir.mkdir(parents=True, exist_ok=True)

    print("=== 1. Deterministic dataset ===")
    dataset_a = generate_dataset(seed=42, n_entities=120, days=120)
    dataset_b = generate_dataset(seed=42, n_entities=120, days=120)
    checksum_match = dataset_a.checksum() == dataset_b.checksum()
    print(f"  rows={dataset_a.row_count}  checksum={dataset_a.checksum()[:16]}...")
    print(f"  reproducible across runs: {checksum_match}")
    labels = dataset_a.label_distribution()
    scenarios = dataset_a.scenario_distribution()
    print(f"  labels={labels}")
    print(f"  scenarios={len(scenarios)} distinct")
    EVIDENCE["dataset"] = {
        "rows": dataset_a.row_count,
        "checksum": dataset_a.checksum(),
        "reproducible": checksum_match,
        "labels": labels,
        "scenario_count": len(scenarios),
        "feature_version": FEATURE_VERSION,
        "feature_count": len(FEATURE_NAMES),
    }

    print("\n=== 2. Leak-free split ===")
    split = split_dataset(dataset_a.rows, strategy=SplitStrategy.ENTITY)
    ok, problems = verify_no_leakage(split, SplitStrategy.ENTITY)
    summary = split.summary()
    print(f"  split={summary}  leakage_ok={ok}")
    if not ok:
        print(f"  PROBLEMS: {problems}")
    print(f"  fraud rates={split.fraud_rates()}")
    EVIDENCE["split"] = {
        "strategy": "ENTITY",
        "summary": summary,
        "leakage_ok": ok,
        "problems": problems,
        "fraud_rates": split.fraud_rates(),
    }

    X_train = rows_to_matrix(split.train)
    y_train = np.asarray([int(r["is_fraud"]) for r in split.train], dtype=int)
    X_test = rows_to_matrix(split.test)
    y_test = np.asarray([int(r["is_fraud"]) for r in split.test], dtype=int)
    y_anomaly = np.asarray([int(r["is_anomaly"]) for r in split.test], dtype=int)
    print(f"  matrix train={X_train.shape} test={X_test.shape}")
    print(f"  train positives={int(y_train.sum())} ({y_train.mean():.3f})")

    print("\n=== 3. Random Forest (supervised fraud) ===")
    pipeline, result = train_random_forest(
        X_train, y_train, output_dir=out_dir, seed=42, n_estimators=200
    )
    probabilities = pipeline.predict_proba(X_test)[:, 1]
    predictions = (probabilities >= 0.5).astype(int)
    rf_metrics = classification_metrics(y_test, predictions, probabilities)
    rf_baseline = baseline_metrics(y_test)
    print(f"  ROC-AUC   {rf_metrics['roc_auc']:.4f}")
    print(f"  PR-AUC    {rf_metrics['pr_auc']:.4f}")
    print(f"  precision {rf_metrics['precision']:.4f}")
    print(f"  recall    {rf_metrics['recall']:.4f}")
    print(f"  f1        {rf_metrics['f1']:.4f}")
    print(f"  baseline  f1={rf_baseline['f1']:.4f} recall={rf_baseline['recall']:.4f}")
    print(f"  confusion {rf_metrics['true_positives']}/{rf_metrics['false_positives']}/"
          f"{rf_metrics['false_negatives']}/{rf_metrics['true_negatives']}")
    beats_baseline = rf_metrics["f1"] > rf_baseline["f1"]
    print(f"  beats baseline: {beats_baseline}")
    EVIDENCE["random_forest"] = {
        "metrics": rf_metrics,
        "baseline": rf_baseline,
        "beats_baseline": beats_baseline,
        "artifact_path": result.artifact_path,
        "artifact_sha256": result.artifact_sha256,
        "algorithm": result.algorithm,
        "row_count": result.row_count,
        "seed": result.seed,
    }

    print("\n=== 4. Model persistence and contract enforcement ===")
    loaded = load_model(result.artifact_path)
    reloaded_probs = loaded.predict_proba(X_test[:50])
    persists = np.allclose(reloaded_probs, probabilities[:50])
    print(f"  reload matches original predictions: {persists}")
    print(f"  declared features: {len(loaded.feature_names)}")
    EVIDENCE["persistence"] = {"reload_matches": bool(persists)}

    print("\n=== 5. Isolation Forest (unsupervised anomaly) ===")
    iso_model, _iso_result = train_isolation_forest(X_train, output_dir=out_dir, seed=42)
    scores = -iso_model.decision_function(X_test)
    iso_predictions = iso_model.predict(X_test)
    iso_metrics = anomaly_metrics(y_anomaly, iso_predictions, scores, k=300)
    base_rate = float(np.mean(y_anomaly))
    print(f"  Precision@300 {iso_metrics['precision_at_k']:.4f}  (base rate {base_rate:.4f})")
    print(f"  Recall@300    {iso_metrics['recall_at_k']:.4f}")
    print(f"  ROC-AUC       {iso_metrics['roc_auc_unsupervised']:.4f}")
    lift = iso_metrics["precision_at_k"] / base_rate if base_rate else 0.0
    print(f"  lift over base rate: {lift:.2f}x")

    # Ranking direction: the top-K by descending score must contain more true
    # anomalies than the bottom-K.
    order = np.argsort(-scores)
    top_k, bottom_k = order[:300], order[-300:]
    top_hits = int(y_anomaly[top_k].sum())
    bottom_hits = int(y_anomaly[bottom_k].sum())
    ranking_ok = top_hits > bottom_hits
    print(f"  ranking direction: top300={top_hits} anomalies, bottom300={bottom_hits} "
          f"-> {'correct' if ranking_ok else 'INVERTED'}")
    EVIDENCE["isolation_forest"] = {
        "metrics": iso_metrics,
        "base_rate": base_rate,
        "lift": lift,
        "ranking_correct": ranking_ok,
        "top_300_hits": top_hits,
        "bottom_300_hits": bottom_hits,
    }

    print("\n=== 6. SHAP explainability ===")
    explainer = ShapExplainer(max_features=8)
    explanation = explainer.explain(pipeline, X_test[:1])
    print(f"  method={explanation.method} reliable={explanation.is_reliable}")
    print(f"  contributions={len(explanation.contributions)}")
    print(f"  caveat names causation: {'causation' in explanation.caveats.lower()}")
    if explanation.contributions:
        top = explanation.contributions[0]
        print(f"  top feature: {top.feature} shap={top.shap_value:+.4f} dir={top.direction}")

    # Consistency: the same row must produce the same attribution twice.
    second = explainer.explain(pipeline, X_test[:1])
    consistent = [c.feature for c in explanation.contributions] == [
        c.feature for c in second.contributions
    ]
    print(f"  deterministic across calls: {consistent}")

    # Contrast: a high-risk and a low-risk row must not look identical.
    ordered = np.argsort(-probabilities)
    high_row = X_test[ordered[:1]]
    low_row = X_test[ordered[-1:]]
    high_exp = explainer.explain(pipeline, high_row)
    low_exp = explainer.explain(pipeline, low_row)
    differ = [c.feature for c in high_exp.contributions] != [
        c.feature for c in low_exp.contributions
    ]
    print(f"  high-risk vs low-risk explanations differ: {differ}")

    global_importance = explainer.global_importance(pipeline, X_test[:200])
    print(f"  global method={global_importance['method']} "
          f"features={len(global_importance['importance'])}")
    EVIDENCE["shap"] = {
        "method": explanation.method,
        "is_reliable": explanation.is_reliable,
        "contribution_count": len(explanation.contributions),
        "deterministic": consistent,
        "high_low_differ": bool(differ),
        "global_method": global_importance["method"],
        "top_global": global_importance["importance"][:5],
    }

    print("\n=== 7. Forecasting backtest ===")
    rng = np.random.default_rng(42)
    series = 100.0 + np.arange(120) * 0.8 + rng.normal(0, 6.0, 120)
    series = np.maximum(series, 0.0)
    bt = backtest(series, horizon=7, folds=3, min_train=21)
    print(f"  folds={bt.folds}")
    print(f"  Holt    MAE={bt.model_metrics['mae']:.4f} RMSE={bt.model_metrics['rmse']:.4f} "
          f"sMAPE={bt.model_metrics['smape']:.2f}")
    print(f"  baseline MAE={bt.baseline_metrics['mae']:.4f} "
          f"RMSE={bt.baseline_metrics['rmse']:.4f} sMAPE={bt.baseline_metrics['smape']:.2f}")
    improvement = (
        (bt.baseline_metrics["mae"] - bt.model_metrics["mae"])
        / bt.baseline_metrics["mae"]
        * 100
        if bt.baseline_metrics["mae"]
        else 0.0
    )
    print(f"  MAE improvement: {improvement:+.2f}%")
    EVIDENCE["forecasting"] = {
        "folds": bt.folds,
        "model": bt.model_metrics,
        "baseline": bt.baseline_metrics,
        "mae_improvement_pct": improvement,
    }

    print("\n=== 8. Insufficient-history behaviour ===")
    short_bt = backtest(np.array([1.0, 2.0, 3.0]), horizon=7, folds=3, min_train=21)
    print(f"  folds={short_bt.folds} (0 means the model correctly refused)")
    EVIDENCE["forecast_refusal"] = {"folds": short_bt.folds, "refused": short_bt.folds == 0}

    print("\n=== 9. Determinism check ===")
    pipeline_b, _ = train_random_forest(
        X_train, y_train, output_dir=out_dir / "det", seed=42, n_estimators=200
    )
    deterministic = np.allclose(
        pipeline_b.predict_proba(X_test[:100])[:, 1], probabilities[:100]
    )
    print(f"  identical predictions on retrain: {deterministic}")
    EVIDENCE["determinism"] = {"retrain_identical": bool(deterministic)}

    report = Path("var/ai/ml_validation.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(EVIDENCE, indent=2, default=str), encoding="utf-8")
    print(f"\n  evidence written to {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
