# ADR-014 — Training Strategy and Evaluation Protocol

**Status:** Accepted
**Date:** 2026-12-04
**Deciders:** ML Engineer, Data Engineer, QA Engineer

## Context

The project has no real customer data. Training a model requires data; evaluating
one requires data the model has not seen. Both must be honest, and the evaluation
must not be flattered by the way the data was prepared.

## Decision

### 1. Synthetic data, explicitly labelled

Generate a deterministic, labelled dataset from a documented scenario catalogue.
Every artefact carries `is_synthetic = true` and a disclaimer.

### 2. Labels derive from the generating process

```python
anomaly = f(scenario, amount, baseline, pattern_present)   # observable deviation
fraud   = anomaly AND rng.random() < scenario.fraud_rate   # strict subset
```

Labels are a function of *observable* properties. A random label is unlearnable
and would make every model look broken.

### 3. Splitting is entity-disjoint or temporal, never random

| Task | Strategy | Reason |
| --- | --- | --- |
| Classification / anomaly | `ENTITY` | Every transaction of an account in exactly one split |
| Forecasting | `TEMPORAL` | Train strictly before test |

Random row-level splitting is **not implemented**, because it is the easiest way
to produce a model that looks excellent and generalises to nothing.

A leakage verifier runs inside the training orchestrator and **refuses to train**
when the invariant fails.

### 4. Rolling features are leak-free by construction

`FeatureBuilder` is stateful: `build()` reads history, `observe()` appends after.
At scoring time the query is bounded with `until=transaction.created_at` and
filtered to strictly earlier rows.

`assert_no_future_leakage` proves it: features computed on a prefix must equal the
corresponding prefix computed on the full series.

### 5. Baselines are recorded alongside every model

```python
baseline = baseline_metrics(y_true)   # "everything is legitimate"
```

A model that cannot beat the trivial baseline is not deployed. Every evaluation
row stores both metric sets.

### 6. Refusal over fabrication

* Below `ai_min_training_rows`: refuse to train.
* Fewer than 20 positive labels: refuse to train.
* Below `ai_forecast_min_history_days`: return no forecast, with a reason.

## Consequences

**Positive**

* Results are reproducible from a seed and a checksum.
* Evaluation numbers mean what they say, given the data.
* The leakage invariant is verified, not assumed.
* Any honest reader can reproduce or challenge the numbers.

**Negative**

* Synthetic patterns are injected, so the model learns the injector's logic, not
  fraud. Metrics overstate real-world performance — documented everywhere.
* The fraud rate (9.5%) is far above reality, so precision is optimistic.
* No adversarial evolution: a real fraudster adapts.

**Neutral**

* The leakage verifier is O(n log n) and therefore a test-level assertion rather
  than a production guard.

## The failure this prevented

An earlier generator assigned labels with `rng.random() < rate`, independent of
the features, and did not populate rolling features. The Isolation Forest scored
ROC-AUC 0.62 against a 0.30 base rate — below random. Two rounds of model tuning
would have been wasted; the defect was in the data.

After fixing label construction and enriching rows with leak-free rolling
features, Precision@300 went from 0.10 to **0.82**.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Real data | None available; and using customer data without a legal basis would be wrong |
| Public fraud datasets (e.g. credit card benchmarks) | Domain mismatch: card transactions are not ledger transfers with accounts and currencies |
| Random train/test split | Leaks; inflates metrics |
| Single holdout instead of entity split | Cannot guarantee account-level disjointness with a simple ratio |
| SMOTE or other resampling | Changes the base rate in ways that make precision uninterpretable |

## Related

* [AI_DATA_PIPELINE](../ai/AI_DATA_PIPELINE.md)
* [AI_EVALUATION](../ai/AI_EVALUATION.md)
* [AI_TEST_STRATEGY](../ai/AI_TEST_STRATEGY.md)
