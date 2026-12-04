# AI_MODEL_GOVERNANCE

## Why governance is a first-class concern

A model that changes customer outcomes without a documented approval is an
uncontrolled system. In a financial context that is unacceptable regardless of
how good the model is.

Governance here means: **who approved which artefact, on what evidence, and what
it is allowed to influence.**

## What a model is allowed to influence

| Output | Influence | Authority |
| --- | --- | --- |
| Risk score | Attached as evidence to a transaction | Advisory |
| Risk category | Decides whether an alert is created | Deterministic policy |
| Anomaly flag | Adds ≤ 8 points to the score | Advisory |
| Reconciliation candidate | Suggested pairing for human review | Advisory |
| Behavioural profile | Reports deviation; flags for review | Advisory |
| Forecast | Reported to operators | Advisory |

**No AI output is an authority over money.** The core risk engine and the
authorised operator remain the decision-makers. This is enforced structurally:
the AI layer has no write path to the ledger, payments or balances.

## Approval chain

```
DEVELOPMENT  ← created by training, no privileges
    │
    │ validate: quality gates must pass
    ▼
VALIDATED    ← has evidence, still cannot serve
    │
    │ approve: a human (or explicit policy) signs off
    ▼
APPROVED     ← may now be activated
    │
    │ activate: one serving version per model
    ▼
ACTIVE       ← answers production requests
```

Each step is a separate call, each records a timestamp, and each refuses invalid
predecessors.

### Who can approve

`POST /ai/models/{id}/evaluate` and `POST /ai/models/train` require
`admin:manage`. Approval in the CLI path passes `approved_by` from the triggering
principal. There is no endpoint that lets a non-admin promote a model.

### The evidence required

| Gate | Requirement |
| --- | --- |
| Metrics present | A missing metric fails validation |
| Threshold met | `roc_auc ≥ 0.70`, `recall ≥ 0.55` for the classifier |
| Baseline recorded | Evaluation stores the trivial baseline for comparison |
| Split declared | `test` split, entity-disjoint |
| Dataset version linked | Provenance |

A model without metrics cannot be validated. A model that fails the gate stays in
`DEVELOPMENT` with the failing metrics recorded — not silently promoted.

## The database-level guarantee

```sql
CONSTRAINT ai_serving_requires_approval
  CHECK (is_serving = false OR status IN ('APPROVED','ACTIVE'))
```

Even a direct `psql` session cannot make an unapproved model serve:

```sql
UPDATE ai_model_versions SET is_serving = true WHERE status = 'DEVELOPMENT';
-- ERROR: new row violates check constraint "ai_serving_requires_approval"
```

This mirror-image of the ledger guards is deliberate: the same principle
(immutability and constraint at the storage layer, not only in application code)
applies to governance state.

## Serving discipline

One serving version per model:

```python
previous = session.execute(
    select(AIModelVersion).where(
        AIModelVersion.model_id == version.model_id,
        AIModelVersion.is_serving.is_(True),
    )
).scalars()
for old in previous:
    old.is_serving = False
    if old.status == ACTIVE:
        old.status = DEPRECATED
```

Activating a new version automatically demotes the old one, so there is never an
ambiguous "which model answered this request?".

The prediction records `model_version_id` and `model_version_number`, so any
score can be traced to the exact artefact that produced it — including after that
artefact is deprecated.

## Deprecation and archiving

| Action | Effect |
| --- | --- |
| `deprecate` | Stops serving, records the timestamp, keeps the artefact |
| `ARCHIVED` | Terminal state; kept for auditability |

Deprecated models are never deleted. Their evaluations, predictions and drift
events remain attributable.

## What governance does **not** permit

| Prohibited | Enforced by |
| --- | --- |
| Auto-activation on training | `ai_auto_activate_models` defaults to `false` |
| Serving an unvalidated model | CHECK constraint + service guard |
| Serving two versions of one model | `activate` demotes the previous |
| Changing a version's metrics after the fact | Versions are append-only in practice; no update endpoint exists |
| Silently swapping on drift | Drift only records an event |

## Change management

### A new version

1. Train (creates a `DEVELOPMENT` version).
2. Evaluate (records metrics + baseline).
3. Validate (must pass gates).
4. Approve (records the approver).
5. Activate (demotes the previous).

Steps 1–5 are individually auditable. There is no "deploy and hope" path.

### A new feature

Requires a `FEATURE_VERSION` bump, which invalidates every existing artefact by
contract. That is intentional: it forces a retrain rather than allowing a silent
input shift.

### A new threshold

Fraud thresholds are configuration (`ai_fraud_*_threshold`), not model
parameters. Changing them changes the *policy*, not the model — and the policy is
recorded on every alert (`policy_code`, `policy_version`).

## Metrics as evidence

Every prediction stores the numbers that produced it:

```json
{
  "model_code": "fraud.risk_classifier",
  "model_version": 1,
  "score": 62,
  "risk_category": "HIGH",
  "anomaly_score": 0.081,
  "is_anomaly": true,
  "features": { "amount": 4995.0, "amount_to_baseline_ratio": 12.4, ... },
  "triggered_rules": [{ "code": "STRUCTURING_PATTERN", "weight": 32, ... }],
  "evaluation_status": "COMPLETED"
}
```

A reviewer can reconstruct the decision without re-running anything.

## Auditability of the governance itself

| Event | Recorded in |
| --- | --- |
| Training attempt | `ai_training_runs` (including failures) |
| Evaluation | `ai_evaluations` (metrics, baseline, confusion matrix) |
| Validation | `ai_model_versions.validated_at` |
| Approval | `approved_at`, `approved_by` |
| Activation | `activated_at`, `is_serving` |
| Deprecation | `deprecated_at`, `status` |
| Drift | `ai_drift_events` |
| Alert review | `ai_risk_alerts.reviewed_by`, `reviewed_at`, `review_note` + audit log |
| Candidate review | `ai_reconciliation_candidates.reviewed_by` + audit log |
| Copilot tool use | `ai_tool_executions` |

## Limitations

| Limitation | Impact |
| --- | --- |
| Approval can be automated by flag | `ai_auto_activate_models=true` bypasses the human step; documented as unsafe for production |
| No four-eyes principle | One principal can train, validate, approve and activate |
| No approval expiry | An approved model stays approvable indefinitely |
| No model retirement policy | Deprecated models accumulate |
| No external audit trail signature | Governance records are not hash-chained (unlike `audit_logs`) |

The four-eyes gap is the most significant: a real deployment would require
separate roles for training and approval. The RBAC supports it (`admin:manage`
vs a hypothetical `model:approve`), but the endpoint currently permits a single
principal to do both.

## Related

* [AI_MLOPS](AI_MLOPS.md)
* [ADR-012 Model registry](../adr/ADR-012-model-registry.md)
* [SECURITY](../security/SECURITY.md)
