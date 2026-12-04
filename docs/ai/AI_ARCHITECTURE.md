# AI_ARCHITECTURE

## Position in the monolith

```
┌──────────────────────────────────────────────────────────────────┐
│  LEDGERCORE CORE (financial, deterministic, authoritative)       │
│  accounts · ledger · transactions · payments · FX · fees         │
│  reconciliation · risk · audit · reporting                       │
└───────────────────────────┬──────────────────────────────────────┘
                            │  ① transactional outbox (same commit)
                            ▼
                    outbox_events  (PENDING)
                            │  ② async claim (SKIP LOCKED)
                            ▼
┌──────────────────────────────────────────────────────────────────┐
│  FINANCIAL INTELLIGENCE (advisory, optional, isolated)           │
│                                                                  │
│  worker ──▶ features ──▶ models ──▶ policy ──▶ ai_* tables       │
│    │                                              │              │
│    └── inbox_events (idempotency)                 ▼              │
│                                              REST API            │
└──────────────────────────────────────────────────────────────────┘
                            │  ③ read-only adapters
                            ▲
                    core tables (SELECT only)
```

The arrows matter: intelligence **reads** the core and **writes only its own
tables**. There is no arrow from the AI layer back into the ledger.

## Why this boundary exists

[ADR-011](../adr/ADR-011-ai-separation.md) records the decision. The short
version:

* Financial invariants are enforced by database transactions in the core. If the
  AI layer could participate in those transactions, a model timeout could roll
  back a valid payment.
* Auditability requires that every financial fact be explainable by
  deterministic rules. An ML score that can *cause* a posting would make the
  ledger depend on an artefact that can be retrained.
* Governance requires that a model change never alter historical records.

## Layer boundaries inside the intelligence module

| Package | Responsibility | May import |
| --- | --- | --- |
| `contracts.py` | Typed read-only interface + projections | nothing from the core |
| `adapters.py` | The **only** implementation that touches core tables | core models (SELECT only) |
| `data/` | Synthetic dataset generation | stdlib, numpy |
| `features/` | Feature engineering | contracts |
| `training/` | Fit, evaluate, register | data, features, mlops |
| `fraud/` | Rules + scoring orchestration | features, explainability, contracts |
| `explainability/` | SHAP with degradation | features |
| `reconciliation/` | Candidate scoring | contracts |
| `behavior/` | Windowed profiles | contracts |
| `forecasting/` | Time series | contracts |
| `copilot/` | LLM + tools + guardrails | contracts, adapters |
| `mlops/` | Registry, governance, drift | models |
| `worker.py` | Event consumer | all of the above |

Enforced by `tests/security/test_ai_security.py::TestReadOnlyGuarantee`, which
inspects source text for forbidden imports and writes.

## Request flow: scoring a transaction

```
POST /api/v1/ai/fraud/score
  │
  ├─ require("risk:read")                 RBAC
  ├─ _require_ai(settings)                feature flag
  │
  ├─ SqlCoreDataReader.transaction_by_id  SELECT only, tenant-scoped
  ├─ FeatureBuilder                       history strictly before this tx
  │     └─ transactions_for_account(until=tx.created_at)
  ├─ evaluate_rules(features)             deterministic, always runs
  ├─ load serving model (if any)          degrades if absent
  │     ├─ predict_proba → model contribution (bounded 45%)
  │     └─ anomaly score → +8 if anomalous
  ├─ category_from_score(score)           deterministic policy
  ├─ ShapExplainer.explain                or RULES_ONLY / unreliable
  │
  ├─ persist AIPrediction (upsert by subject)
  ├─ persist AIExplanation
  ├─ persist AIRiskAlert if HIGH/CRITICAL (deduplicated)
  └─ commit
```

Composition is deliberate: **rules contribute 55%, the model at most 45%**. A
model can never single-handedly drive a critical classification.

## Event-driven flow

```
TransactionService.create_transfer()
  ├─ post journal
  ├─ update balances
  ├─ transition → COMPLETED
  ├─ enqueue_event(transaction.completed)   ← same DB transaction
  └─ COMMIT

OutboxEvent(status=PENDING)
  │
  └─ IntelligenceWorker.run_once()
        ├─ SELECT ... FOR UPDATE SKIP LOCKED
        ├─ handle(event, session)
        │     ├─ build features from history
        │     ├─ score
        │     └─ persist prediction/alert
        ├─ inbox_events(consumer='financial_intelligence', event_id) UNIQUE
        └─ COMMIT
```

Because the claim is a separate transaction from the business commit, a worker
crash loses nothing: the event stays `PENDING` and is claimed again.

## Degradation matrix

| Failure | Effect on core | Effect on intelligence |
| --- | --- | --- |
| `ai_enabled=false` | None | Endpoints return `422 ai_disabled` |
| No serving model | None | Score from rules; status `DEGRADED` |
| Model artefact missing | None | Load fails, rules-only, warning logged |
| Model feature contract mismatch | None | Load refused, rules-only |
| SHAP unavailable | None | `FEATURE_IMPORTANCE` or `NONE`, `is_reliable=false` |
| Worker stopped | None | Predictions delayed; nothing corrupts |
| Worker crash mid-batch | None | Event retried; inbox prevents duplicates |
| Ollama unreachable | None | Copilot answers deterministically |
| MLflow unavailable | None | Artefacts on disk; no tracking run |
| External LLM not opted in | None | `NullProvider` used |

## Configuration surface

All under `LEDGERCORE_AI_*`. Grouped:

| Group | Key settings |
| --- | --- |
| Master switches | `AI_ENABLED`, `AI_COPILOT_ENABLED`, `AI_WORKER_ENABLED` |
| Paths | `AI_ARTIFACTS_DIR`, `AI_MODELS_DIR`, `AI_DATASETS_DIR` |
| Scoring | `AI_FRAUD_REVIEW_THRESHOLD`, `_HIGH_`, `_CRITICAL_` |
| Explainability | `AI_EXPLAINABILITY_ENABLED`, `AI_SHAP_MAX_FEATURES` |
| Behaviour | `AI_BEHAVIOR_WINDOWS`, `AI_BEHAVIOR_MIN_TRANSACTIONS` |
| Reconciliation | `AI_RECONCILIATION_MIN_SCORE`, `_HIGH_CONFIDENCE`, `_MEDIUM_CONFIDENCE` |
| Forecasting | `AI_FORECAST_HORIZON_DAYS`, `AI_FORECAST_MIN_HISTORY_DAYS` |
| MLOps | `AI_MLFLOW_ENABLED`, `AI_AUTO_ACTIVATE_MODELS`, `AI_DRIFT_PSI_THRESHOLD` |
| Copilot | `AI_LLM_PROVIDER`, `AI_LLM_BASE_URL`, `AI_LLM_MODEL`, `AI_COPILOT_ALLOW_EXTERNAL_LLM` |

## Storage

15 tables, all prefixed `ai_`:

| Table | Rows | Retention note |
| --- | --- | --- |
| `ai_models` | small | Permanent |
| `ai_model_versions` | small | Permanent (governance history) |
| `ai_dataset_versions` | small | Permanent (reproducibility) |
| `ai_training_runs` | medium | 1 year |
| `ai_evaluations` | medium | 1 year |
| `ai_predictions` | high (one per scored subject) | 180 days |
| `ai_explanations` | high | 180 days |
| `ai_risk_alerts` | medium | `AI_FRAUD_ALERT_RETENTION_DAYS` (365) |
| `ai_behavioral_profiles` | high | 90 days |
| `ai_reconciliation_candidates` | medium | 180 days |
| `ai_forecasts` | low | 1 year |
| `ai_drift_events` | low | 1 year |
| `ai_conversations` | low | 180 days |
| `ai_messages` | medium | 180 days |
| `ai_tool_executions` | medium | 1 year (audit) |

No table stores a copy of a transaction. Predictions reference the subject by
UUID and keep only a bounded feature summary.

## Why not microservices

The intelligence layer is a separate *module*, not a separate deployment. Reasons:

* It shares the database, and a network hop would add latency without isolation
  benefit at this scale.
* Extraction is straightforward later: the only coupling is
  `contracts.py` + `adapters.py`, which is exactly the seam a service would need.
* Operational simplicity matters more than theoretical purity for a system that
  must run on a laptop.

[ADR-001](../adr/ADR-001-modular-monolith.md) covers the broader rationale.

## Related

* [ADR-011 AI separation](../adr/ADR-011-ai-separation.md)
* [ADR-013 Asynchronous AI processing](../adr/ADR-013-async-ai-processing.md)
* [ADR-020 Fallback strategy](../adr/ADR-020-ai-fallback-strategy.md)
