# AI_OVERVIEW

## Purpose

The Financial Intelligence layer adds **analysis** on top of the deterministic
financial core: fraud scoring, explainability, intelligent reconciliation,
behavioural analytics, forecasting, a read-only copilot, and ML governance.

It exists to answer questions the core deliberately does not:

| Question | Answered by | Notes |
| --- | --- | --- |
| How much money does this account hold? | **Core ledger** | Authoritative, exact, auditable |
| Is this transaction unusual? | **Intelligence** | Advisory signal only |
| Why did the model flag it? | **Intelligence (SHAP)** | Influence, not causation |
| Should we block the transaction? | **Core risk policy** | Deterministic, operator-controlled |
| Which reconciliation pairs look plausible? | **Intelligence** | Human decides |
| What volume should we expect next week? | **Intelligence** | Operational flow, not balances |

## The one rule that governs everything

> **The intelligence layer is additive. The core works exactly the same with it
> disabled, broken, absent, or slow.**

This is not aspirational — it is tested. `tests/integration/test_intelligence_integration.py::TestCoreIndependence`
proves that transfers complete with AI disabled, that scoring never mutates a
balance or creates a journal, and that the core data adapter contains no write
statement.

## What the AI can and cannot do

### It can

* **Detect** anomalies and unusual patterns
* **Classify** risk into LOW / MEDIUM / HIGH / CRITICAL
* **Compare** behaviour across time windows
* **Recommend** reconciliation matches
* **Explain** which features influenced a model output
* **Forecast** operational indicators
* **Prioritise** alerts
* **Generate** human-readable summaries
* **Answer** operator questions from typed tools

### It cannot

| Prohibited | Enforced by |
| --- | --- |
| Create or modify journals | The AI layer imports no ledger writer; tested statically |
| Change balances | No write path to `customer_balances`; tested behaviourally |
| Execute payments or transfers | No such tool exists in the copilot registry |
| Approve or reject transactions | The core risk engine is the decision authority |
| Reverse transactions | No reversal capability in the AI layer |
| Ignore authorization | Every endpoint checks RBAC; every tool checks permission |
| Run arbitrary SQL | No dynamic SQL; all queries are parameterised ORM |
| Act autonomously on money | Maximum autonomy is "flag for human review" |

## Component map

```
Financial Intelligence
├── data/            Synthetic dataset generator (deterministic, labelled, leak-free)
├── features/        Feature engineering (27 features, no identity, no leakage)
├── fraud/           Rules + ML scoring + policy composition
├── explainability/  SHAP local/global explanations with honest degradation
├── reconciliation/  Scored candidate matching (advisory)
├── behavior/        Windowed operational profiles (no personal inference)
├── forecasting/     Baselines + exponential smoothing, temporal backtest
├── copilot/         LLM abstraction, typed tools, guardrails
├── mlops/           Registry, governance, evaluation, drift
├── training/        Orchestration: dataset → train → evaluate → register
├── worker.py        Async event consumer (off the money path)
├── adapters.py      The only read path into the core
└── contracts.py     Explicit, typed read-only interface
```

## Guarantees

| Guarantee | Mechanism |
| --- | --- |
| Core independence | AI is a separate consumer; disabled by default |
| No silent duplication | `inbox_events` dedup; predictions are upserted per subject |
| Model governance | DB CHECK: serving requires APPROVED/ACTIVE |
| Honest degradation | Missing model ⇒ rules-only score with `DEGRADED` status |
| No fabricated explanations | SHAP failure ⇒ `is_reliable=False` with a caveat |
| Tenant isolation | Organisation always from the token; tested |
| Read-only copilot | Closed tool set; every tool requires a `*:read` permission |

## Default configuration

Everything is **off** by default:

```env
LEDGERCORE_AI_ENABLED=false
LEDGERCORE_AI_COPILOT_ENABLED=false
LEDGERCORE_AI_WORKER_ENABLED=false
LEDGERCORE_AI_MLFLOW_ENABLED=false
LEDGERCORE_AI_LLM_PROVIDER=none
```

Turning `ai_enabled` on gives you scoring, behaviour, forecasting and model
management. No LLM, no MLflow and no GPU is required for any of it.

## Measured results (synthetic data)

Trained on 31 285 synthetic rows (120 entities, 120 days), entity-disjoint test
split:

| Model | Metric | Value | Baseline |
| --- | --- | --- | --- |
| Random Forest (fraud) | ROC-AUC | **0.897** | 0.500 (random) |
| Random Forest (fraud) | Recall | **0.846** | 0.000 (all-legitimate) |
| Random Forest (fraud) | Precision | 0.340 | — |
| Isolation Forest | Precision@300 | **0.820** | 0.281 (base rate) |
| Isolation Forest | ROC-AUC vs anomaly | 0.719 | 0.500 |
| Forecast (Holt) | MAE improvement | **+12.2%** over moving average | — |

**These numbers describe the pipeline, not production fraud detection.** The data
is synthetic and the fraud patterns are injected, so a model that learns them
will always look better than it would on real adversarial traffic. This caveat is
repeated in the API response and in `IMPLEMENTATION_STATUS.md`.

## Reading order

1. [AI_ARCHITECTURE](AI_ARCHITECTURE.md) — how the layer is wired
2. [AI_DATA_PIPELINE](AI_DATA_PIPELINE.md) — data generation and flow
3. [AI_FEATURE_ENGINEERING](AI_FEATURE_ENGINEERING.md) — the 27 features
4. [AI_FRAUD_DETECTION](AI_FRAUD_DETECTION.md) — rules + models + policy
5. [AI_EXPLAINABILITY](AI_EXPLAINABILITY.md) — SHAP and its limits
6. [AI_COPILOT](AI_COPILOT.md) — tools, guardrails, LLM options
7. [AI_MLOPS](AI_MLOPS.md) and [AI_MODEL_GOVERNANCE](AI_MODEL_GOVERNANCE.md)
8. [AI_SECURITY](AI_SECURITY.md) — the threat model
9. [AI_OPERATIONS](AI_OPERATIONS.md) — running it day to day
