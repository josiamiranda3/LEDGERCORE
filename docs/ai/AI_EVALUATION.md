# AI_EVALUATION

## Principle

Every number in this document was produced by running the code. No metric was
estimated, rounded up from memory, or copied from a paper.

> **The dataset is synthetic.** These results demonstrate that the pipeline,
> evaluation protocol and governance work. They do **not** indicate production
> fraud-detection quality.

## Protocol

| Element | Value |
| --- | --- |
| Dataset | `synthetic-transactions` v1.0.0, seed 42 |
| Entities / days | 120 / 120 |
| Rows | 31 285 |
| Fraud rate | 9.5% |
| Anomaly rate | 30.1% |
| Split | `ENTITY` (disjoint by account) |
| Train / val / test | 18 728 / 6 415 / 6 142 |
| Leakage check | Passed (`verify_no_leakage`) |
| Baseline | "everything is legitimate" |

The `ENTITY` split is the important choice: every transaction of a given account
appears in exactly one split. A row-level split would let the model memorise an
account's behaviour and then be "tested" on the same account.

## Model 1 — Random Forest (supervised fraud classifier)

**Configuration:** 200 trees, max depth 12, min samples leaf 5,
`class_weight="balanced_subsample"`, seed 42, 27 features.

| Metric | Value |
| --- | --- |
| **ROC-AUC** | **0.8969** |
| PR-AUC | 0.3941 |
| **Recall** | **0.8460** |
| Precision | 0.3401 |
| F1 | 0.4851 |
| Accuracy | 0.7906 |
| False positive rate | 0.1980 |
| False negative rate | 0.1540 |
| True positives / negatives | 492 / 4 756 |
| False positives / negatives | 955 / 90 |

### Baseline comparison

| Metric | Model | Baseline | Delta |
| --- | --- | --- | --- |
| Recall | 0.846 | 0.000 | **+0.846** |
| F1 | 0.485 | 0.000 | **+0.485** |
| ROC-AUC | 0.897 | 0.500 | **+0.397** |

The baseline predicts "legitimate" for everything, achieving 79% accuracy and
zero recall. Any model that reports accuracy without a baseline is hiding behind
the base rate.

### Reading the numbers honestly

**Precision 0.34 means two thirds of alerts are false positives.** At a 9.5% base
rate that is expected: `precision ≈ recall × prevalence / (recall × prevalence + FPR × (1−prevalence))`.

This is precisely why:

* the output is *advisory*, never a decision;
* the review queue exists;
* the response carries a disclaimer;
* a real deployment needs a cost-weighted threshold, not the default 0.5.

## Model 2 — Isolation Forest (unsupervised anomaly detector)

**Configuration:** 200 trees, contamination 0.10, seed 42. Trained **without
labels**; labels used only for evaluation.

| Metric | Value | Reference |
| --- | --- | --- |
| **Precision@300** | **0.820** | base rate 0.281 → **2.9× lift** |
| Recall@300 | 0.143 | — |
| ROC-AUC vs anomaly labels | 0.7186 | 0.500 random |
| Predicted anomaly rate | 0.0487 | — |

### Why Precision@K and not ROC-AUC

An analyst can only review a bounded number of alerts. Precision@300 answers
directly: "of the 300 most anomalous transactions, how many are genuinely
anomalous?" — 246 of 300.

ROC-AUC is reported for completeness but is the wrong metric here: it weights the
entire ranking equally, including the tail no human will ever look at.

### A documented failure that was fixed

The first implementation scored **ROC-AUC 0.62** against a 0.30 base rate — worse
than random. Two defects, both in the data generation rather than the model:

1. **Labels were random.** `is_anomaly = rng.random() < rate` made the label
   independent of the generated features. No model can learn that.
2. **Rolling features were absent.** The dataset had no per-account baseline, so
   `amount_to_baseline_ratio` was a sentinel for every row — the very feature
   the label depended on was invisible.

After fixing label construction (labels derived from observable deviation) and
enriching rows with leak-free rolling features, Precision@300 went from **0.10 to
0.82**.

This is documented because it is the most instructive event in the layer: the
model was never the problem, and tuning it would have been wasted effort.

## Model 3 — Forecasting (Holt linear smoothing)

**Configuration:** α=0.35, β=0.1, damping φ=0.9. Temporal backtest, 3 folds,
horizon 7.

| Metric | Holt | Moving average | Improvement |
| --- | --- | --- | --- |
| MAE | **7.4697** | 8.5024 | **+12.2%** |
| RMSE | **9.11** | 10.58 | +13.9% |
| sMAPE (%) | **8.40** | 9.56 | +12.1% |

The improvement is modest and real. The system selects Holt only when it beats
the baseline; otherwise it reports the moving average and says so.

## Model 4 — Reconciliation matcher

Not an ML model — a weighted scoring function. Evaluated by construction:

| Property | Verified by |
| --- | --- |
| Exact pair scores ≥ 0.85 | `test_exact_pair_scores_high_confidence` |
| Currency mismatch blocks | `test_currency_mismatch_is_a_hard_block` |
| Amount drift lowers score | `test_amount_drift_lowers_the_score` |
| Time distance lowers score | `test_time_distance_lowers_the_score` |
| Factors sum to their contribution | `test_factor_contributions_are_explainable` |
| Ambiguity is flagged | `test_close_scores_are_flagged_for_review` |

There is no labelled corpus of true matches, so no precision/recall is claimed.
Reporting one would require inventing ground truth.

## Evaluation metrics catalogue

| Metric | Where | Note |
| --- | --- | --- |
| Precision, recall, F1 | Classification | Per-class zero_division=0 |
| ROC-AUC | Classification | Needs both classes present |
| PR-AUC | Classification | Preferred under class imbalance |
| Confusion matrix | Classification | TP/FP/TN/FN stored as counts |
| FPR, FNR | Classification | Derived from the matrix |
| Precision@K, Recall@K | Anomaly | The review-capacity metric |
| Predicted anomaly rate | Anomaly | Sanity check for contamination |
| MAE, RMSE | Forecasting | Absolute error |
| sMAPE | Forecasting | Safe with zeros |
| MAPE | Forecasting | **Only when no actual is zero** |
| PSI | Drift | Feature and prediction distributions |

### Deliberate omissions

| Not reported | Why |
| --- | --- |
| Calibration curves | Probabilities are not presented as calibrated |
| Brier score | Meaningless without calibration |
| Lift/decile charts | Would need a stable base rate to be interpretable |
| Business cost matrix | No cost data exists in a simulation |

## Reproducing

```bash
# 1. trained artefacts and registry rows
python -m ledgercore.cli ai-train --seed 42 --entities 120 --days 120 --activate

# 2. the dataset alone, with checksum
python -m ledgercore.cli ai-dataset --seed 42

# 3. the evaluation tests
pytest tests/unit/test_intelligence_ml.py -q

# 4. re-evaluate the serving model through the API
curl -X POST localhost:8000/api/v1/ai/models/{id}/evaluate -H "Authorization: Bearer $TOKEN"
```

Determinism: the same `--seed` produces the same dataset checksum and the same
model predictions. Verified by
`test_training_is_reproducible` and `test_is_deterministic_for_a_fixed_seed`.

## Known limitations of this evaluation

| Limitation | Impact |
| --- | --- |
| Synthetic data with injected patterns | Metrics overstate real-world performance |
| Fraud rate 9.5% vs a realistic ≪1% | Precision is optimistic and not transferable |
| No adversarial behaviour | Real fraud adapts |
| Single seed | No variance estimate across seeds |
| No temporal holdout for classification | Entity split is correct for this task, but a production model would also need a temporal split |
| No drift observed in evaluation | The drift machinery is tested on synthetic shifts, not real drift |

## Related

* [AI_TEST_STRATEGY](AI_TEST_STRATEGY.md)
* [AI_MLOPS](AI_MLOPS.md)
* [AI_DATA_PIPELINE](AI_DATA_PIPELINE.md)
