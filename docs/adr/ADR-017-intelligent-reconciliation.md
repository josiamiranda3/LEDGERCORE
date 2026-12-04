# ADR-017 — Intelligent Reconciliation

**Status:** Accepted
**Date:** 2026-12-04
**Deciders:** Financial Systems Engineer, AI Engineer, Data Engineer

## Context

The deterministic reconciler matches on external reference first, then on
amount + currency + time window — and refuses to match when more than one
candidate fits. That is correct, but it leaves a real operational gap: when two
records differ slightly (a typo in a reference, a two-day settlement lag, a small
rounding difference), the deterministic matcher reports `MISSING_INTERNAL` and a
human must investigate from scratch.

## Decision

Add an **advisory scoring layer** that proposes candidate pairings.

### Scoring

Six documented, additive factors summing to 1.0:

| Factor | Weight | Measure |
| --- | --- | --- |
| `amount` | 0.40 | Relative closeness |
| `time` | 0.20 | Temporal distance (0 beyond 7 days) |
| `reference` | 0.20 | String similarity |
| `description` | 0.10 | String similarity |
| `currency` | 0.05 | Compatibility |
| `type` | 0.05 | Compatibility |

Because the weights sum to 1.0, the score is directly interpretable: 0.90 means
"nine tenths of the evidence agrees".

### Hard constraints, never weighted

1. **Currency mismatch is a blocker.** A BRL settlement can never match a USD
   payment, regardless of amount similarity.
2. **Ambiguity is surfaced.** Two candidates within 0.05 means the system does not
   know; both are flagged `LOW` and marked ambiguous.

### Advisory only

* No automatic confirmation.
* No journal modification.
* No discrepancy deletion.
* The deterministic reconciler remains the authority.

## Consequences

**Positive**

* An operator sees *why* a pair was suggested, factor by factor.
* Ambiguity is escalated instead of guessed — the failure mode that silently
  corrupts reconciliation.
* The same interface can host a learned scorer later without changing the API or
  the safety rules.

**Negative**

* Weights are hand-tuned, not fitted to observed analyst behaviour.
* Character-based similarity misses semantic equivalence.
* No multi-record matching (one external ↔ several internal).

**Neutral**

* The score is a similarity, not a probability, and the API says so in every
  explanation.

## Why not a trained model

There is **no labelled corpus of true matches**. Inventing ground truth from the
deterministic matcher's own output would produce a model that has learned to
imitate the matcher — a circular evaluation with impressive-looking metrics and no
information.

When real labelled matches exist, the factor function can be replaced behind the
same interface. That is the point of keeping `score_pair()` a pure function.

## The safety rule that matters most

```python
if len(scored) >= 2 and (scored[0].score - scored[1].score) < 0.05:
    for candidate in scored[:2]:
        candidate.blocking_issues.append("ambiguous: another candidate scores within 0.05")
        candidate.confidence = "LOW"
```

Automatic selection of the marginally higher candidate is exactly how
reconciliation errors get baked into books and discovered a quarter later.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Loosen the deterministic matcher's tolerance | Removes the guarantee that ambiguity is escalated |
| Train a classifier on the matcher's own labels | Circular; measures imitation, not accuracy |
| Fuzzy matching library (e.g. `fuzzywuzzy`) | Adds a dependency for a 3-line `difflib` call |
| Embedding similarity on descriptions | Requires a model at reconciliation time for a marginal gain |

## Related

* [AI_RECONCILIATION](../ai/AI_RECONCILIATION.md)
* [RECONCILIATION](../domain/RECONCILIATION.md)
