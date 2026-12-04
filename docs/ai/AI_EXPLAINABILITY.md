# AI_EXPLAINABILITY

## What is explained and why

Risk decisions affect people. An operator who cannot understand *why* a
transaction was flagged cannot review it responsibly, and a customer who cannot
be told anything meaningful cannot contest it.

LEDGERCORE therefore explains three things, at three levels of fidelity:

| Layer | Method | Fidelity | Always available |
| --- | --- | --- | --- |
| Deterministic rules | Explicit evidence per rule | Exact | **Yes** |
| Model output | SHAP (TreeExplainer) | Exact for tree ensembles | Only with a model |
| Degraded fallback | Global impurity importance | Indicative, global | When SHAP fails |

## The honesty contract

Three statements appear in the code, the API responses and this document:

1. **SHAP shows influence, not causation.**
   `CAUSALITY_CAVEAT` is attached to every explanation.
2. **A degraded explanation says it is degraded.** `is_reliable=False` plus a
   caveat naming the actual failure.
3. **No attribution is ever fabricated.** If nothing can be computed, the method
   is `NONE` and the narrative says so.

## SHAP implementation

### Local explanation

```python
ShapExplainer(max_features=10).explain(pipeline, matrix_row)
```

Steps:

1. Split the pipeline into `transformer` (StandardScaler) and `estimator`.
2. Transform the row with the **same** scaler the model was trained with.
3. `shap.TreeExplainer(estimator).shap_values(transformed)`.
4. Normalise SHAP's various output shapes to a 1-D vector per row.
5. Rank by `|shap_value|`, keep the top N.
6. Build the narrative.

Output:

```json
{
  "method": "SHAP",
  "base_value": 0.1473,
  "output_value": 0.2911,
  "contributions": [
    {
      "feature": "zscore_amount",
      "label": "how far the amount sits from the account's norm",
      "value": 4.7,
      "shap_value": 0.0812,
      "direction": "increases",
      "relative_weight": 0.41
    }
  ],
  "narrative": "The model's output was most influenced by features that raised the risk score: ...",
  "caveats": "SHAP attributions describe how the model's inputs influenced its output ...",
  "is_reliable": true
}
```

### Global importance

`ShapExplainer.global_importance(pipeline, sample_matrix)` returns mean absolute
SHAP per feature over a sample (default 200 rows), ordered descending. This is
the "what does this model care about overall" view, used for model comparison and
documentation.

### Shape normalisation

SHAP returns different structures depending on model and task. The normaliser
handles all of them:

| SHAP returns | Handling |
| --- | --- |
| `list[array]` (binary classifier) | Take the positive class |
| `ndarray (rows, features, classes)` | Take the last class |
| `ndarray (rows, features)` | Use as-is |
| `ndarray (features,)` | Reshape to one row |

A test asserts local explanations produce between 1 and `max_features`
contributions with valid directions and weights.

## Narrative generation

```python
build_narrative(contributions) →
  "The model's output was most influenced by features that
   raised the risk score: <a>, <b>;
   and lowered the risk score: <c>."
```

Rules for the narrative:

* Uses "influenced", never "caused" or "because of".
* Names features in plain language via `FEATURE_LABELS`.
* Never exceeds four features, so it stays readable.
* Returns a neutral sentence when nothing moved the score materially.

`test_narrative_never_claims_causation` asserts the word "caused" never appears.

## Graceful degradation

```
SHAP succeeds          → method="SHAP",  is_reliable=True
SHAP raises            → method="FEATURE_IMPORTANCE" (or "NONE"),
                          is_reliable=False,
                          caveats names the exception type
No model at all        → method="RULES_ONLY", is_reliable=True,
                          narrative = rule evidence
```

`RULES_ONLY` is marked **reliable** because rule evidence is exact and fully
auditable — there is nothing probabilistic about it. Only model-based
explanations can be unreliable.

The `NONE` case (an estimator with no `feature_importances_` and no SHAP
support):

```python
Explanation(
    method="NONE",
    is_reliable=False,
    narrative="No reliable explanation is available for this model. "
              "Review the underlying rule evidence instead.",
    caveats="SHAP could not explain this model (TypeError). No attribution is fabricated.",
)
```

Tested explicitly with an opaque estimator.

## Confidence in the explanation

A SHAP attribution is only meaningful if the underlying features are meaningful.
With two prior transactions, `amount_to_baseline_ratio` is nearly arbitrary.

```python
def confidence_from_history(history_size: float) -> float:
    return min(1.0, log1p(history_size) / log1p(30))
```

When confidence < 0.5, the caveat is extended:

> "Limited history (2 prior transactions), so attributions are less reliable."

## The rule evidence (the part that always works)

Even with every model deleted, every score has an explanation, because the rules
carry their own:

```json
{
  "code": "STRUCTURING_PATTERN",
  "description": "Amount sits just below a common reporting threshold",
  "weight": 32,
  "severity": "CRITICAL",
  "evidence": { "amount": 4995.0, "note": "just below a reporting threshold" }
}
```

This is why the rules are the floor of the architecture: they are simultaneously
the detector and the explanation.

## Persistence

`ai_explanations` stores one row per explanation:

| Column | Purpose |
| --- | --- |
| `prediction_id` | Links to the scored subject |
| `model_version_id` | Which model produced it (not just the code) |
| `method` | `SHAP` / `FEATURE_IMPORTANCE` / `RULES_ONLY` / `NONE` |
| `base_value`, `output_value` | SHAP's expected and actual outputs |
| `contributions` | Full top-N contribution list |
| `top_features` | Redundant convenience copy for the API |
| `narrative`, `caveats` | Human-readable text |
| `is_reliable` | Whether the method supports the claim |
| `computed_at` | When |

Storing `model_version_id` is what makes the explanation **attributable**: two
explanations for the same transaction at different times can be traced to
different model versions. A test verifies this association.

## API

```
GET /api/v1/ai/fraud/transactions/{transaction_id}/explanation
```

Returns the prediction, its rules, the SHAP contributions, the narrative and the
caveats. Returns `404` when the transaction has not been scored, with a message
telling the caller to score it first — rather than an empty explanation that
would look like "nothing suspicious".

## What is deliberately not claimed

| Not claimed | Reason |
| --- | --- |
| Causality | SHAP is a local additive attribution of model output |
| That a high SHAP value means the transaction *is* fraud | It means the model weighted it heavily |
| That the explanation would satisfy a regulator | No regulatory framework was applied |
| Counterfactual explanations | Not implemented; a real "what would change the decision" analysis would need a different method |

## Related

* [AI_FRAUD_DETECTION](AI_FRAUD_DETECTION.md)
* [ADR-016 Explainability](../adr/ADR-016-explainability.md)
