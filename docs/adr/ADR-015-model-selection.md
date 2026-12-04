# ADR-015 — Model Selection

**Status:** Accepted
**Date:** 2026-12-04
**Deciders:** ML Engineer, AI Engineer, Principal Backend Engineer

## Context

Three modelling problems need a solution: supervised fraud classification,
unsupervised anomaly detection, and operational forecasting. For each there is a
ladder of sophistication, and the temptation is to start at the top.

## Decision

Start at the **lowest complexity that clears the measured bar**, and justify each
step with a measurement.

### Fraud classification — Random Forest

| Property | Value |
| --- | --- |
| Algorithm | `RandomForestClassifier` (scikit-learn) |
| Result | ROC-AUC 0.897, recall 0.846 |
| Why not XGBoost | Reaches 0.90 without an extra dependency, GPU, or tuning infrastructure |

The decisive factor is explainability: `shap.TreeExplainer` is **exact** for tree
ensembles. With explainability as a hard requirement, a model whose explanations
are approximations would need additional justification.

### Anomaly detection — Isolation Forest

| Property | Value |
| --- | --- |
| Algorithm | `IsolationForest` |
| Result | Precision@300 0.820 (2.9× lift over base rate) |
| Why | Purpose-built for tabular anomaly detection with no labels |

`contamination` is recorded as an **assumption**, not a learned parameter. The
artefact metadata says so, and the API never presents the anomaly score as a
probability.

### Forecasting — Holt's linear smoothing

| Property | Value |
| --- | --- |
| Algorithm | Damped Holt, implemented in ~20 lines |
| Result | +12.2% MAE over the moving-average baseline |
| Why not Prophet/ARIMA | Each adds a heavy dependency for a series with ~90 noisy points |

Damping (φ=0.9) is essential: an undamped linear trend turns a three-day spike
into a permanent regime.

### Model selection is empirical

```python
use_ets = bt.folds > 0 and bt.model_metrics["mae"] <= bt.baseline_metrics["mae"]
```

If the complex model does not beat the simple one in temporal backtesting, the
simple one is reported — and the response explains why.

## Consequences

**Positive**

* Three dependencies total (`scikit-learn`, `numpy`, `shap`), all pure CPU.
* Exact SHAP explanations for the classifier.
* Training runs in ~2.5 s; inference in ~2–5 ms.
* The system runs on a laptop with no GPU.

**Negative**

* Gradient boosting would likely reach ROC-AUC 0.93–0.95 on this data.
* A neural approach might capture interactions the forest misses.
* No hyperparameter search was performed; the parameters are reasonable, not tuned.

**Neutral**

* The registry and contract make replacing any model a contained change.

## What would change the decision

| Trigger | Response |
| --- | --- |
| Real data with a materially different distribution | Re-run the comparison under the same protocol |
| Explainability requirement relaxed | Evaluate XGBoost; compare ROC-AUC and PR-AUC on the same split |
| Series longer than ~2 years | Revisit Prophet/sARIMA for seasonality |
| Label volume above ~100k | Consider a gradient-boosted model with calibrated probabilities |

None of these is implemented. They are documented conditions, not intentions.

## Explicitly avoided

| Avoided | Why |
| --- | --- |
| Deep learning | No dataset size to justify it; no GPU; unexplainable |
| AutoML | Hides the evaluation protocol, which is the part that matters |
| Ensembling | Would improve a metric on synthetic data and prove nothing |
| Calibrated probabilities | Would be presented as meaningful, and there is no basis to calibrate against |

## Related

* [AI_FRAUD_DETECTION](../ai/AI_FRAUD_DETECTION.md)
* [AI_FORECASTING](../ai/AI_FORECASTING.md)
* [AI_EVALUATION](../ai/AI_EVALUATION.md)
