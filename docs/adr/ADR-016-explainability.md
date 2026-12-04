# ADR-016 — Explainability with SHAP

**Status:** Accepted
**Date:** 2026-12-04
**Deciders:** AI Engineer, Financial Systems Engineer, Security Engineer

## Context

A risk score that cannot be explained is unusable in a financial context. An
operator cannot review it, a customer cannot contest it, and an auditor cannot
accept it.

But explanation methods are frequently misused: SHAP values are presented as
causal, or an "explanation" is invented when the method does not apply.

## Decision

Use **SHAP (TreeExplainer)** for model explanations, with three non-negotiable
rules.

### 1. Every explanation states it is not causal

`CAUSALITY_CAVEAT` is attached to every explanation object, persisted with it, and
returned by the API:

> "SHAP attributions describe how the model's inputs influenced its output for
> this specific case. They do not prove causation and do not replace an
> investigation."

A test asserts the word "caused" never appears in a generated narrative.

### 2. Degradation is declared, never disguised

| Situation | Method | `is_reliable` |
| --- | --- | --- |
| SHAP succeeds | `SHAP` | `true` |
| SHAP fails, impurity importance available | `FEATURE_IMPORTANCE` | `false` |
| No model at all | `RULES_ONLY` | `true` (rules are exact) |
| Nothing attributable | `NONE` | `false` |

The `FEATURE_IMPORTANCE` fallback explicitly says it is *global*, not per-case:

> "SHAP failed (TypeError); these are global impurity importances, not per-case
> attributions."

### 3. No attribution is fabricated

When nothing can be computed:

> "No reliable explanation is available for this model. Review the underlying
> rule evidence instead." — `is_reliable: false`

### Exactness

`TreeExplainer` computes **exact** Shapley values for tree ensembles (not an
approximation), which is why Random Forest was preferred over boosting
([ADR-015](ADR-015-model-selection.md)).

### The rules are the floor

Even with every model deleted, every score has an explanation: each rule hit
carries the measurements that triggered it. `RULES_ONLY` is marked *reliable*
because rule evidence is exact and fully auditable — nothing probabilistic about
it.

## Consequences

**Positive**

* Every score can be explained, worst case by its rules.
* Explanations are attributable to a specific `model_version_id`.
* A reviewer can see exactly what moved a score and by how much.
* Honest degradation means an analyst never reads a fabricated attribution.

**Negative**

* SHAP costs 20–80 ms per explanation — the dominant inference cost.
* TreeExplainer only works for tree models; a future neural model would need
  KernelSHAP (much slower) or a different method.
* Per-feature attribution is still not causal reasoning.

**Neutral**

* Explanations are persisted, so they can be reviewed without recomputation.

## Confidence reporting

```python
confidence = min(1.0, log1p(history_size) / log1p(30))
```

Below 0.5, the caveat is extended: attributions from two prior transactions are
nearly arbitrary, and saying so is more useful than a confident-looking chart.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| LIME | Approximate, non-deterministic; SHAP is exact for trees |
| Feature importance only | Global, not per-case; useless for reviewing one transaction |
| Attention weights (if a deep model) | Not attributions; widely misinterpreted |
| No explanation | Unacceptable in a financial decision context |
| Counterfactual explanations only | Answers a different question ("what would change it"), useful but not a substitute |

## Related

* [AI_EXPLAINABILITY](../ai/AI_EXPLAINABILITY.md)
* [AI_FRAUD_DETECTION](../ai/AI_FRAUD_DETECTION.md)
