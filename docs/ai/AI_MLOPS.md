# AI_MLOPS

## Principle

A model is not a file. It is a **governed artefact** with a lineage, an
evaluation, an approval and a lifecycle. This document describes how that is
enforced.

## The pipeline

```
generate dataset (seed) ──▶ register dataset version
        │
        ▼
split (entity-disjoint) ──▶ verify_no_leakage  ──▶ refuse if it fails
        │
        ▼
train ──▶ artefact + JSON sidecar (feature contract, checksum, metrics)
        │
        ▼
evaluate on held-out test ──▶ persist AIEvaluation (metrics + baseline + confusion)
        │
        ▼
register version (DEVELOPMENT)
        │
        ▼
validate ──▶ quality gates ──▶ VALIDATED   (or refuse)
        │
        ▼
approve ──▶ APPROVED
        │
        ▼
activate ──▶ ACTIVE + is_serving=true (demotes the previous)
```

One command drives it:

```bash
python -m ledgercore.cli ai-train --seed 42 --entities 120 --days 120 --activate
```

Or through the API: `POST /api/v1/ai/models/train` (requires `admin:manage`).

## Artefacts

Every training run produces two files:

```
var/ai/models/fraud_risk_classifier_rf_a1b2c3d4.joblib   ← the model
var/ai/models/fraud_risk_classifier_rf_a1b2c3d4.json     ← the contract
```

The sidecar is not optional:

```json
{
  "algorithm": "RandomForestClassifier",
  "feature_names": ["amount", "log_amount", ...],
  "feature_version": "1.0.0",
  "hyperparameters": { "n_estimators": 200, "max_depth": 12, ... },
  "row_count": 18728,
  "seed": 42,
  "trained_at": "2026-12-04T10:44:09+00:00",
  "library_versions": { "scikit-learn": "1.9.1", "numpy": "2.5.5", "python": "3.12.14" },
  "artifact_sha256": "547960c6..."
}
```

`load_model()` **refuses** an artefact whose `feature_names` or
`feature_version` differ from the running code:

```python
if declared != FEATURE_NAMES:
    raise ValueError("model was trained with a different feature contract")
```

This is what prevents the classic production incident where a feature is added,
the code is deployed, and the old model silently produces nonsense because the
input vector shifted by one position.

## Model registry

`ai_models` — stable identity (code, kind, task).
`ai_model_versions` — immutable trained artefact with governance state.

| Column | Purpose |
| --- | --- |
| `version` | Monotonic per model |
| `algorithm` | `RandomForestClassifier`, `IsolationForest`, ... |
| `status` | Lifecycle state |
| `is_serving` | Whether this version answers requests |
| `dataset_version_id` | Which data trained it |
| `artifact_path`, `artifact_sha256` | Where it is and that it is unchanged |
| `feature_names`, `feature_version` | The contract |
| `hyperparameters` | Reproducibility |
| `metrics` | The headline numbers |
| `training_seed`, `training_rows` | Reproducibility |
| `library_versions` | Environment |
| `trained_at`, `validated_at`, `approved_at`, `activated_at` | Timeline |

## Lifecycle states

```
DEVELOPMENT ──validate──▶ VALIDATED ──approve──▶ APPROVED ──activate──▶ ACTIVE
     │                        │                                          │
     └────────────────────────┴──────────────deprecate──────────────▶ DEPRECATED
                                                                         │
                                                                     ARCHIVED
```

### Enforced transitions

| Transition | Guard | Failure |
| --- | --- | --- |
| `validate` | Metrics must pass quality gates | `422 quality_gate_failed` with the failing metrics |
| `approve` | Must be `VALIDATED` | `409 model_not_validated` |
| `activate` | Must be `APPROVED` | `409 model_not_approved` |

**Activation is never automatic** unless `ai_auto_activate_models=true`, and even
then only versions that passed quantification are promoted.

### The database also enforces it

```sql
CONSTRAINT ai_serving_requires_approval
  CHECK (is_serving = false OR status IN ('APPROVED','ACTIVE'))
```

A direct SQL `UPDATE` that tries to serve an unapproved model fails. Tested by
`test_activation_requires_approval`.

## Quality gates

```python
QUALITY_GATES = {
    "RISK_CLASSIFICATION":   {"roc_auc": 0.70, "recall": 0.55},
    "ANOMALY_DETECTION":     {"precision_at_k": 0.40},
    "FORECASTING":           {"smape": 60.0},          # lower is better
    "RECONCILIATION_MATCHER": {},                       # rule-based, no gate
}
```

Deliberately modest. The purpose is to block obviously useless models, not to
force a particular score. A model at ROC-AUC 0.55 would be worse than the rules
alone, and letting it serve would degrade the system.

`smape` is inverted (lower is better) and the validator handles that explicitly —
a subtle detail that would otherwise let a bad forecasting model through.

## Evaluation records

`ai_evaluations` stores every evaluation with:

| Field | Purpose |
| --- | --- |
| `model_version_id` | Which artefact |
| `dataset_version_id` | Which data |
| `split` | `test` / `validation` |
| `metrics` | Precision, recall, F1, ROC-AUC, PR-AUC, confusion counts, FPR, FNR |
| `baseline_metrics` | The trivial baseline for comparison |
| `confusion_matrix` | TP/FP/TN/FN |
| `sample_count` | How many rows |
| `status` | `COMPLETED` / `DEGRADED` / `FAILED` / `SKIPPED` |
| `evaluated_at` | When |

Storing the baseline is what makes the numbers interpretable. "Recall 0.85" means
nothing without knowing the baseline was 0.00.

## Dataset versioning

`ai_dataset_versions` records `generator`, `seed`, `row_count`, `feature_version`,
`label_distribution`, `scenario_distribution` and a content `checksum`.

Two runs with the same seed produce the same checksum, so a training run is
reproducible from its record alone. Verified by
`test_is_deterministic_for_a_fixed_seed`.

## Drift detection

### Statistics

PSI (Population Stability Index) between a reference sample and a current sample:

```python
edges = quantiles(reference, 10)
ref_share, cur_share = histograms
PSI = Σ (cur_share − ref_share) · ln(cur_share / ref_share)
```

| PSI | Severity |
| --- | --- |
| < 0.10 | LOW |
| 0.10 – 0.25 | MEDIUM |
| 0.25 – 0.50 | HIGH |
| ≥ 0.50 | CRITICAL |

Threshold is `ai_drift_psi_threshold` (default 0.2).

### What is monitored

| Kind | Compares |
| --- | --- |
| `FEATURE` | Per-feature distribution, reference vs current |
| `PREDICTION` | Risk score distribution |
| `DATA` | Reserved for raw-input checks |
| `PERFORMANCE` | Reserved for metric degradation |

### Persistence and alerting

`ai_drift_events` stores kind, feature, statistic, value, threshold, significance
and severity. The metric
`ledgercore_ai_model_drift_events_total{kind,significant}` is incremented.

### What drift does **not** do

**Drift never retrains or swaps a model automatically.** It records an event and
increments a metric. A human decides. Automatic model swapping on drift is how
systems end up serving a model nobody validated.

## MLflow integration

Optional, and optional in the strong sense: `ai_mlflow_enabled=false` by default,
and the tracker degrades cleanly.

```python
class MlflowTracker:
    def status(self) -> MlflowStatus: ...      # never raises
    def log_training(...) -> str | None: ...   # returns None when unavailable
```

When enabled and importable, a training run logs parameters (seed, dataset size,
feature version, checksum), metrics, and the model artefact. When unavailable,
training still completes and the artefact is still registered in the Postgres
registry.

**The Postgres registry is the source of truth for governance; MLflow is a
convenience for experiment browsing.** Losing the MLflow server never loses a
model's provenance, because the provenance lives in `ai_model_versions`.

## Reproducibility checklist

| Item | Recorded in |
| --- | --- |
| Seed | `ai_model_versions.training_seed`, sidecar |
| Dataset version | `ai_model_versions.dataset_version_id` |
| Dataset checksum | `ai_dataset_versions.checksum` |
| Features used | `ai_model_versions.feature_names` |
| Feature version | `ai_model_versions.feature_names` + sidecar |
| Hyperparameters | `ai_model_versions.hyperparameters` |
| Metrics | `ai_model_versions.metrics`, `ai_evaluations.metrics` |
| Library versions | `ai_model_versions.library_versions` |
| Code version | Not recorded (no git SHA captured) — **documented gap** |

The last row is a real gap: `library_versions` captures the environment but not
the repository commit. Adding `git rev-parse HEAD` to the sidecar is a one-line
change and is listed as future work.

## Training run records

`ai_training_runs` captures every attempt, including failures:

| Field | Purpose |
| --- | --- |
| `algorithm`, `seed`, `hyperparameters` | What was attempted |
| `status` | `RUNNING` / `COMPLETED` / `FAILED` / `CANCELLED` |
| `metrics`, `row_count`, `feature_count` | Outcome |
| `started_at`, `finished_at`, `duration_seconds` | Timing |
| `error_message` | Why it failed |
| `mlflow_run_id` | Link to the tracker, when enabled |

A failed run is recorded with its error rather than vanishing. "The training
failed last Tuesday and nobody noticed" becomes visible.

## API

| Endpoint | Purpose | Permission |
| --- | --- | --- |
| `GET /ai/models` | Catalogue with versions | `risk:read` |
| `GET /ai/models/{id}` | One model | `risk:read` |
| `GET /ai/models/{id}/versions` | Version history | `risk:read` |
| `GET /ai/models/{id}/metrics` | Evaluation history | `risk:read` |
| `POST /ai/models/{id}/evaluate` | Re-evaluate serving version | `admin:manage` |
| `POST /ai/models/train` | Train and register | `admin:manage` |
| `GET /ai/model-drift` | Recent drift events | `risk:read` |
| `GET /ai/health` | Component status | `report:read` |

## Limitations

| Limitation | Consequence |
| --- | --- |
| No automatic retraining | Drift is detected but recovery is manual |
| No scheduled evaluation | Metrics are point-in-time, not continuously monitored |
| No code-version capture | A commit SHA would strengthen reproducibility |
| MLflow untested against a real server | The integration path is implemented and degrades correctly, but has not been exercised against a live tracking server |
| No model A/B testing | One serving model at a time |
| No rollback endpoint | Re-activating a previous version is possible via the registry service, but there is no dedicated API |

## Related

* [AI_MODEL_GOVERNANCE](AI_MODEL_GOVERNANCE.md)
* [ADR-012 Model registry](../adr/ADR-012-model-registry.md)
* [ADR-014 Training strategy](../adr/ADR-014-training-strategy.md)
