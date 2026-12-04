# AI_RECONCILIATION

## Position

Intelligent reconciliation is **advisory**. The deterministic reconciler in
`modules/reconciliation` remains the authority: it decides what is matched, what
is an exception, and what is real. The AI layer only *suggests* pairings a human
might accept.

## The scoring model

A candidate pair is scored with documented, additive factors summing to 1.0:

| Factor | Weight | Measures |
| --- | --- | --- |
| `amount` | 0.40 | Relative closeness of the two amounts |
| `time` | 0.20 | Temporal distance (0 beyond 7 days) |
| `reference` | 0.20 | String similarity of external references |
| `description` | 0.10 | Similarity of the external description to the internal reference |
| `currency` | 0.05 | Compatibility (hard blocker if different) |
| `type` | 0.05 | Operation-type compatibility |

Because the weights sum to 1.0, the score is directly interpretable: 0.90 means
"nine tenths of the evidence agrees", not "90% probability".

```python
score = Σ (weight_i × raw_score_i)
```

### Amount similarity

```python
relative = |a − b| / max(|a|, |b|, 0.01)
score = max(0, 1 − relative × 4)
```

Identical amounts → 1.0. A 10% gap → 0.6. A 25% gap → 0.0. The factor of 4 is
deliberate: reconciliation differences are usually exact or catastrophic, and a
linear ramp would treat a rounding cent the same as a missing digit.

### Time similarity

```python
hours = |t_external − t_internal| / 3600
score = max(0, 1 − hours / 168)      # 7 days
```

### Reference similarity

`difflib.SequenceMatcher(...).ratio()` — cheap, dependency-free, adequate for
identifiers of the same family.

## Hard constraints

Two things are **never** weighted away:

### Currency mismatch

```python
if external_currency != internal_currency:
    blocking.append(f"currency mismatch: external {x} vs internal {y}")
    score = 0.0
    confidence = "NO_MATCH"
```

A BRL settlement can never be matched to a USD payment. No amount of amount
similarity justifies it. Tested by
`test_currency_mismatch_is_a_hard_block`.

### Ambiguity

```python
if len(scored) >= 2 and (scored[0].score − scored[1].score) < 0.05:
    for candidate in scored[:2]:
        candidate.blocking_issues.append("ambiguous: another candidate scores within 0.05")
        candidate.confidence = "LOW"
```

Two candidates within 0.05 means the system does not know. It says so, and the
pair goes to review. Auto-selecting the higher one is how reconciliation errors
get baked into books.

## Confidence categories

| Category | Threshold | Meaning |
| --- | --- | --- |
| `HIGH` | ≥ 0.85 | Strong evidence, safe to suggest prominently |
| `MEDIUM` | ≥ 0.65 | Plausible; worth a look |
| `LOW` | ≥ 0.55 | Weak; surfaced for completeness |
| `NO_MATCH` | < 0.55 or blocked | No suggestion |

Thresholds are configuration:
`ai_reconciliation_high_confidence`, `_medium_confidence`, `_min_score`.

## What a candidate contains

```
source record   → external_reference, amount, currency, timestamp
candidate       → internal reference, payment id, amount, currency, timestamp
score           → 0.0000 – 1.0000, stored as NUMERIC(6,4)
confidence      → HIGH / MEDIUM / LOW / NO_MATCH
factors[]       → name, weight, raw_score, contribution, human-readable detail
explanation     → "Suggested because amount contributed 0.40 ... Overall similarity 0.900.
                   This is a similarity score, not a probability."
blocking_issues → ["currency mismatch: ..."] when blocked
model_version   → which matcher version produced it
status          → SUGGESTED / ACCEPTED / REJECTED / NEEDS_REVIEW
```

## Review workflow

```
POST /api/v1/ai/reconciliation/candidates/{id}/review
{ "accepted": true, "note": "confirmed against provider portal" }
```

Guards:

* A `NO_MATCH` candidate cannot be accepted.
* A blocked candidate cannot be accepted until the blocking issue is resolved.
* Every review records actor, timestamp and a mandatory note.
* An audit entry is written.

**Accepting a suggestion does not reconcile anything.** It records a human
judgement. Applying it is a separate, deliberate act in the reconciliation
module — and even there, the deterministic path decides.

## Safety properties

| Property | Enforcement |
| --- | --- |
| No automatic confirmation | `status` starts as `SUGGESTED`; only a review changes it |
| No journal modification | The module cannot import a ledger writer (tested) |
| No discrepancy deletion | Items are never deleted; only reviewed |
| No currency-blind matching | Hard blocker |
| No reuse of a pairing | `UNIQUE (organization_id, external_reference, internal_payment_id)` |
| Full audit trail | `ai_tool_executions` and the review fields |

## Worked example

External record: `PSP-4471`, 100.00 BRL, 10:00:12.
Internal payment: `PSP-4471`, 100.00 BRL, 10:00:15.

```
amount    0.40 × 1.000 = 0.400
time      0.20 × 1.000 = 0.200
reference 0.20 × 1.000 = 0.200
currency  0.05 × 1.000 = 0.050
type      0.05 × 1.000 = 0.050
description 0.10 × 0.0  = 0.000
                         ─────
                score  = 0.900  → HIGH
```

Now with the amount at 90.00 instead of 100.00:

```
amount    0.40 × 0.600 = 0.240   (10% relative gap)
time      0.20 × 1.000 = 0.200
reference 0.20 × 1.000 = 0.200
currency  0.05 × 1.000 = 0.050
type      0.05 × 1.000 = 0.050
                         ─────
                score  = 0.740  → MEDIUM
```

The operator sees exactly which factor dropped and by how much.

## API

| Endpoint | Purpose |
| --- | --- |
| `POST /api/v1/ai/reconciliation/suggest` | Generate candidates for unreconciled items |
| `GET /api/v1/ai/reconciliation/candidates` | List (filter status/confidence) |
| `GET /api/v1/ai/reconciliation/candidates/{id}` | Detail with factors |
| `POST /api/v1/ai/reconciliation/candidates/{id}/review` | Accept or reject |

## Why this is not a trained model

The matcher is rule-based on purpose ([ADR-017](../adr/ADR-017-intelligent-reconciliation.md)):

* There is no labelled dataset of true matches. Inventing one would produce a
  model whose metrics mean nothing.
* The factors are exactly what a reconciliation analyst would consider, so the
  result is immediately explicable to the person who must approve it.
* When a labelled corpus exists, the same interface can host a learned scorer
  without changing the API or the safety rules.

## Limitations

| Limitation | Consequence |
| --- | --- |
| Reference similarity is character-based | `PSP-4471` and `PSP4471` score moderately, not perfectly |
| No fuzzy date semantics | A weekend gap counts as plain elapsed time |
| No multi-record matching | A single external record cannot match several internals (and vice versa) |
| Factors are hand-tuned | Not fitted to observed analyst behaviour |
| English/Portuguese-agnostic | Descriptions are compared literally |

## Related

* [RECONCILIATION](../domain/RECONCILIATION.md) — the authoritative engine
* [ADR-017 Intelligent reconciliation](../adr/ADR-017-intelligent-reconciliation.md)
