# AI_FRAUD_DETECTION

## Two layers, one policy

```
transaction ──▶ ① deterministic rules  ──┐
              │   (always available)      │
              │                           ├──▶ ③ policy ──▶ score / category / alert
              └─▶ ② ML models ────────────┘
                   (optional, bounded)
```

The composition is deliberate:

```python
score = min(100, rules_score + round(model_probability * 100 * 0.45) + (8 if anomalous else 0))
```

* **Rules contribute up to 100 point-equivalents** — they are the interpretable
  floor and never depend on a model.
* **The model contributes at most 45 points.** A model cannot single-handedly
  drive a critical classification.
* **An anomaly adds a bounded 8 points.** An anomaly score is *not* a fraud
  probability and is never treated as one.

## Layer 1 — deterministic rules

Eleven rules, each with a stable code, weight and severity.

| Code | Weight | Severity | Fires when |
| --- | --- | --- | --- |
| `AMOUNT_ABOVE_HISTORY` | 30 | HIGH | Amount ≥ 4× the account's historical mean |
| `AMOUNT_ZSCORE_HIGH` | 25 | HIGH | Amount ≥ 3σ from the account's own mean |
| `VELOCITY_BURST` | 28 | HIGH | ≥ 6 transactions in the last hour |
| `VELOCITY_DAILY_HIGH` | 18 | MEDIUM | ≥ 15 transactions in 24 hours |
| `RAPID_REPEAT` | 22 | HIGH | Two transactions within 30 seconds |
| `STRUCTURING_PATTERN` | 32 | **CRITICAL** | Amount just below a reporting threshold |
| `ROUND_AMOUNT_LARGE` | 12 | LOW | Large round figure (≥ 1000, ≥ 3 trailing zeros) |
| `OUT_OF_HOURS` | 8 | LOW | Operation between 00:00 and 05:00 |
| `HISTORY_OF_FAILURES` | 15 | MEDIUM | Account failure rate ≥ 25% |
| `NEW_ACCOUNT_LARGE_MOVE` | 20 | MEDIUM | ≥ 5000 within 7 days of opening |
| `ANOMALY_HISTORY` | 16 | MEDIUM | ≥ 3 previous anomalies on the account |

### Design rules for the rule layer

1. **Never depend on a model.** If every artefact is gone, rules still run.
2. **Never fire on missing data.** `MISSING_SENTINEL` values are ignored, not
   treated as zero.
3. **Thresholds are configuration**, exposed as `RuleThresholds` and tested to
   be overridable.
4. **Every hit carries evidence** — the measurements that triggered it, stored
   with the prediction.

Verified by 8 unit tests including `test_missing_values_never_trigger_rules` and
`test_thresholds_are_configurable`.

## Layer 2 — Machine Learning

### Random Forest (supervised classification)

| Property | Value |
| --- | --- |
| Algorithm | `RandomForestClassifier` |
| Pipeline | `StandardScaler` → forest |
| Estimators | 200 |
| Max depth | 12 |
| Min samples leaf | 5 |
| Class weight | `balanced_subsample` |
| Seed | configurable, default 42 |

`class_weight="balanced_subsample"` is not optional. Fraud is rare; an unweighted
forest predicts "legitimate" almost always while showing 90% accuracy and zero
recall — the classic trap.

**Measured (synthetic, entity-disjoint test split):**

| Metric | Value |
| --- | --- |
| ROC-AUC | **0.897** |
| PR-AUC | 0.394 |
| Recall | **0.846** |
| Precision | 0.340 |
| F1 | 0.485 |
| False positive rate | 0.198 |
| False negative rate | 0.154 |

Baseline ("everything is legitimate"): recall 0.000, F1 0.000. The model clearly
earns its complexity.

> Precision of 0.34 is honest: at a 9.5% base rate, two thirds of alerts are
> false positives. That is why the output is *advisory* and why the review queue
> exists. A real deployment needs a much lower base rate and a cost-weighted
> threshold, neither of which can be simulated credibly here.

### Isolation Forest (unsupervised anomaly detection)

| Property | Value |
| --- | --- |
| Algorithm | `IsolationForest` |
| Estimators | 200 |
| Contamination | 0.10 (an assumption, recorded in the artefact) |
| Training | Unsupervised — labels unused |

**Measured:**

| Metric | Value | Base rate |
| --- | --- | --- |
| Precision@300 | **0.820** | 0.281 |
| Recall@300 | 0.143 | — |
| ROC-AUC vs anomaly | 0.719 | 0.500 |

Precision@300 of 0.82 means: if an analyst reviews the top 300 most anomalous
transactions, 82% are genuinely anomalous — a 2.9× lift. That is the metric that
matters for a finite review capacity.

**The contamination parameter is an assumption about the outlier rate, not a
learned quantity.** It is stored in the artefact metadata so nobody mistakes the
anomaly score for a calibrated probability.

## Policy layer

The **only** thing that turns a score into an action is a deterministic policy:

```python
category = category_from_score(
    score,
    (ai_fraud_review_threshold,      # default 45
     ai_fraud_high_threshold,        # default 65
     ai_fraud_critical_threshold),   # default 85
)
```

| Category | Action |
| --- | --- |
| LOW | Recorded only |
| MEDIUM | Recorded; visible in listings |
| HIGH | Alert created for human review |
| CRITICAL | Alert created; flagged to operations |

No branch in this code path blocks, approves, or moves money. The core risk
engine (`modules/risk`) remains the system of record for decisions, and the AI
score is attached as *additional evidence*.

## Output contract

Every prediction stores:

| Field | Purpose |
| --- | --- |
| `prediction_id`, `subject_type`, `subject_id` | What was scored |
| `model_code`, `model_version_id`, `model_version_number` | Which artefact |
| `score` (0–100), `risk_category` | The verdict |
| `anomaly_score`, `is_anomaly` | The unsupervised signal, clearly separate |
| `features` (bounded summary) | What the model saw |
| `triggered_rules` | The interpretable evidence |
| `explanation_summary` | Human-readable narrative |
| `evaluation_status` | `COMPLETED` / `DEGRADED` / `FAILED` |
| `inference_ms`, `correlation_id` | Performance and traceability |
| `evaluated_at` | When |

`evaluation_status = DEGRADED` is used whenever the model was absent or failed.
The caller can therefore distinguish "scored with full machinery" from "scored
by rules alone" — the API never pretends.

## Alerting and review

Alerts are raised for HIGH/CRITICAL only, one per subject:

```python
existing = session.execute(
    select(AIRiskAlert).where(
        AIRiskAlert.subject_type == "transaction",
        AIRiskAlert.subject_id == transaction.transaction_id,
        AIRiskAlert.organization_id == organization_id,
    )
).scalar_one_or_none()
```

Review states: `OPEN` → `IN_REVIEW` → `CONFIRMED` / `FALSE_POSITIVE` / `DISMISSED`
/ `ESCALATED`. Every review records the actor, the timestamp and a mandatory note,
and writes an audit entry.

**Reviewing an alert changes nothing financial.** It records a human judgement.

## False-positive tracking

`status = FALSE_POSITIVE` is a first-class state, not a deletion. That makes
`GET /ai/fraud/alerts?status=FALSE_POSITIVE` a usable quality signal, and it is
the input a future threshold-tuning job would need.

## Why Random Forest and not XGBoost

[ADR-015](../adr/ADR-015-model-selection.md) records the reasoning:

* Random Forest reaches ROC-AUC 0.90 on this task — the remaining headroom is
  mostly label noise from synthetic generation, not model capacity.
* It needs no additional dependency, no GPU and no tuning infrastructure.
* `TreeExplainer` gives **exact** SHAP values, which matters when explainability
  is a hard requirement.

Boosting would be reconsidered if a real dataset showed a materially better
result under the same evaluation protocol.

## Known limitations of this detector

| Limitation | Consequence |
| --- | --- |
| Trained on synthetic data with injected patterns | Metrics overstate real-world performance |
| Base fraud rate is ~9.5%, far above reality | Precision is optimistic and not transferable |
| No adversarial behaviour | A real fraudster adapts; this model does not model that |
| No temporal drift in training | Production drift monitoring exists but is untested against real drift |
| Category thresholds are global | Per-segment thresholds would be better with real volume |

These are repeated in the API response and in `IMPLEMENTATION_STATUS.md`.

## API

| Endpoint | Purpose |
| --- | --- |
| `POST /api/v1/ai/fraud/score` | Score one transaction |
| `GET /api/v1/ai/fraud/alerts` | List alerts (filter by status/severity) |
| `GET /api/v1/ai/fraud/alerts/{id}` | One alert |
| `POST /api/v1/ai/fraud/alerts/{id}/review` | Record a human decision |
| `GET /api/v1/ai/fraud/transactions/{id}/explanation` | SHAP explanation |
| `GET /api/v1/ai/fraud/predictions` | Prediction history |

## Related

* [AI_EXPLAINABILITY](AI_EXPLAINABILITY.md)
* [ADR-015 Model selection](../adr/ADR-015-model-selection.md)
* [ADR-012 Model registry](../adr/ADR-012-model-registry.md)
