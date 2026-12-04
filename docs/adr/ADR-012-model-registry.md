# ADR-012 — Model Registry and Governance

**Status:** Accepted
**Date:** 2026-12-04
**Deciders:** MLOps Engineer, AI Engineer, Security Engineer

## Context

A model file on disk has no identity, no history and no approval. Once two
versions exist, nobody can say which one produced a given score, and nothing
prevents an unvalidated artefact from serving production traffic.

## Decision

Maintain a **governance registry in PostgreSQL**, backed by database constraints.

### Model

`ai_models` (stable identity) and `ai_model_versions` (immutable artefacts).

### Lifecycle

```
DEVELOPMENT → VALIDATED → APPROVED → ACTIVE → DEPRECATED → ARCHIVED
```

Each transition is a separate method with its own precondition:

| Transition | Requires |
| --- | --- |
| `validate` | Metrics pass quality gates |
| `approve` | Status is `VALIDATED` |
| `activate` | Status is `APPROVED`; demotes the previous serving version |

### Database enforcement

```sql
CONSTRAINT ai_serving_requires_approval
  CHECK (is_serving = false OR status IN ("APPROVED","ACTIVE"))
```

An unapproved model cannot serve even via direct SQL.

### Recorded per version

Algorithm, artefact path, SHA-256, feature contract, hyperparameters, metrics,
dataset version, seed, library versions, and the timestamps of every transition.

## Consequences

**Positive**

* Every score is attributable to an exact artefact and dataset.
* Promotion requires evidence, not intention.
* Retraining is reproducible from the registry record alone.
* Deprecating a model does not delete its history.

**Negative**

* Extra ceremony for a quick experiment (four calls instead of one).
* Registry rows accumulate forever (by design).
* The registry is the source of truth, so MLflow alone is insufficient — a
  deliberate choice, not an oversight.

**Neutral**

* Quality gates are modest and configuration-driven, so they block the useless
  without blocking the merely modest.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| MLflow registry only | Ties governance to an optional service; unavailable by default |
| File naming convention | No approval, no metrics, no audit |
| Model serving with a config flag | No precondition; any file could serve |
| Automatic promotion on metric improvement | Removes the human decision, and metrics on synthetic data are not sufficient evidence |

## Related

* [AI_MLOPS](../ai/AI_MLOPS.md)
* [AI_MODEL_GOVERNANCE](../ai/AI_MODEL_GOVERNANCE.md)
