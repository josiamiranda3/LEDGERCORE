# ADR-019 — Privacy and Data Minimisation in the AI Layer

**Status:** Accepted
**Date:** 2026-12-04
**Deciders:** Security Engineer, Data Engineer, AI Engineer

## Context

An analytics layer is a natural privacy hazard: it invites copying data "just in
case", storing full transaction payloads for convenience, and using identifiers as
features because they are available.

Each of those creates a re-identification vector and a retention obligation.

## Decision

Apply **data minimisation by construction** across the AI layer.

### 1. Typed projections, not table copies

The core is read through `contracts.py`, which declares exactly what crosses the
boundary:

```python
@dataclass(frozen=True, slots=True)
class TransactionProjection:
    transaction_id, organization_id, reference, transaction_type, status,
    amount, currency, functional_amount, fee_amount,
    source_account_id, destination_account_id, created_at, completed_at, description
```

No holder name, document, e-mail, phone, address or card data appears in any
projection. Adding one requires editing the contract — a visible, reviewable act.

### 2. No identifiers as features

`FORBIDDEN_FEATURES` excludes `account_id`, `organization_id`, `transaction_id`,
`entity_id`, `counterparty_account_id`, `reference`, `user_id`.

Both a privacy and a modelling decision: identifiers invite memorisation and have
no behavioural meaning.

### 3. Only a bounded feature summary is persisted

```python
KEPT = ("amount", "amount_to_baseline_ratio", "zscore_amount", "velocity_1h",
        "velocity_24h", "minutes_since_previous", "hour_of_day", "is_weekend",
        "is_round_amount", "is_just_below_threshold", "history_size")
```

Eleven numbers, rounded to four decimals. Not the 27-feature model vector, and
certainly not the transaction.

### 4. Description length, never content

`description_length` is a feature. The text itself is never stored in `ai_*`
tables and never reaches a model.

### 5. No personal inference

Behavioural analytics describes *operational patterns*: amounts, counts, timing,
currency mix, counterparty breadth. A test asserts the indicator keys contain no
personal attributes:

```python
forbidden = {"age", "gender", "income", "occupation", "nationality"}
assert not (set(profile.indicators) & forbidden)
```

### 6. External transmission is opt-in

```env
LEDGERCORE_AI_COPILOT_ALLOW_EXTERNAL_LLM=false
```

No tenant data leaves the deployment unless an operator explicitly enables it,
and the risk is documented in [AI_SECURITY](../ai/AI_SECURITY.md).

### 7. Retention policies documented

| Table | Retention |
| --- | --- |
| Predictions, explanations | 180 days |
| Behavioural profiles | 90 days |
| Conversations, messages | 180 days |
| Tool executions | 1 year (audit) |
| Model versions, datasets | Permanent (provenance) |

**Automation is not implemented** — a documented gap. Deleting governance history
automatically would be worse than leaving it.

## Consequences

**Positive**

* The AI tables hold no PII, so a breach of them exposes scores, not people.
* No re-identification vector through features.
* External LLM use is impossible by accident.
* Behavioural analytics cannot become surveillance.

**Negative**

* Some analyses are harder: without full descriptions, text-based fraud signals
  are unavailable.
* Adding a field to a projection requires touching a shared contract.
* 180-day retention requires manual operation.

**Neutral**

* The dataset generator is synthetic, so no real data ever enters the training
  path.

## What is explicitly not done

| Not done | Reason |
| --- | --- |
| Differential privacy | Adds noise that would corrupt the risk scores this system exists to produce |
| Federated learning | No multi-party setting |
| Anonymisation pipeline | Nothing personally identifiable enters in the first place |
| Automated retention job | Not implemented; documented as a gap |
| Consent management | Out of scope for a simulation; would be mandatory in production |

## Related

* [AI_SECURITY](../ai/AI_SECURITY.md)
* [AI_DATA_PIPELINE](../ai/AI_DATA_PIPELINE.md)
* [SECURITY](../security/SECURITY.md)
