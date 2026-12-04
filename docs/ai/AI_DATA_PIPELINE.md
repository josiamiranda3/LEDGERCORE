# AI_DATA_PIPELINE

## Principle

Models are only as trustworthy as the data that produced them. Since this project
has no real customer data, it uses **synthetic data that is explicitly labelled
as such** — and the pipeline is designed so that swapping in real data later
changes one module, not the architecture.

## Synthetic dataset

Generator: `ledgercore.modules.intelligence.data.synthetic.generate_dataset`

```bash
python -m ledgercore.cli ai-dataset --seed 42 --entities 120 --days 120
```

### Determinism

Every identifier is derived from the seed:

```python
uuid.UUID(bytes=sha256(f"{seed}:{namespace}:{index}").digest()[:16])
```

Consequences:

* Two runs with `seed=42` produce byte-identical output.
* The dataset checksum is stable, so a training run can be reproduced exactly.
* No clock, no OS entropy, no environment dependency.

Verified by `test_is_deterministic_for_a_fixed_seed`.

### Documented scenarios

| Scenario | Share | Fraud rate | Anomaly rate | Injected pattern |
| --- | --- | --- | --- | --- |
| `NORMAL` | 58% | 0% | 1% | Lognormal amounts, weekday effect |
| `HIGH_VALUE` | 9% | 35% | 85% | 4–12× the account baseline |
| `HIGH_FREQUENCY` | 8% | 30% | 80% | Bursts of 8–25 operations |
| `BEHAVIOUR_CHANGE` | 7% | 20% | 70% | Mean shifts mid-history |
| `DUPLICATE` | 5% | 45% | 60% | Near-identical repeats |
| `CURRENCY_MIX` | 4% | 5% | 25% | BRL/USD/EUR spread |
| `RISK_STRUCTURING` | 4% | 60% | 90% | Amounts just under a threshold |
| `DORMANT_REACTIVATION` | 3% | 25% | 75% | Long gap, then activity |
| `ROUND_AMOUNT` | 1% | 10% | 40% | Consistently round figures |
| `RECONCILIATION_DIVERGENCE` | 1% | 0% | 55% | Likely to diverge externally |

Shares sum to 1.0 and are asserted by a test. The catalogue lives in
`SCENARIO_CATALOG` and is the single source of truth for both generation and
documentation.

### Label construction

This is the part most synthetic datasets get wrong, so it is explicit here.

**Anomaly** is computed from the *observable deviation*, not a coin flip:

```python
def _anomaly_label(scenario, amount, baseline, pattern_present) -> int:
    if scenario is NORMAL:
        return 1 if amount > baseline * 6.5 else 0     # genuine outliers
    if not pattern_present:
        return 0                                        # label noise
    if scenario is HIGH_VALUE:
        return 1 if amount > baseline * 4.0 else 0
    ...
```

**Fraud** is a strict subset of anomaly:

```python
def _fraud_label(scenario, is_anomaly, rng) -> int:
    if not is_anomaly:
        return 0                       # all fraud is unusual
    return 1 if rng.random() < spec.fraud_rate else 0   # not all unusualness is fraud
```

A test asserts `fraud ⊆ anomaly`; a data set where fraud could be "normal" would
teach the model a contradiction.

> **Historical note.** An earlier version assigned labels with
> `rng.random() < rate`, independent of the generated features. The resulting
> Isolation Forest scored *below* random (ROC-AUC 0.62 vs a 0.30 base rate)
> because the labels were, by construction, unlearnable. Fixing the label
> construction — not the model — raised Precision@300 from 0.10 to 0.82. This is
> documented rather than hidden because it is the most instructive bug in the
> whole layer.

### Rolling feature enrichment

The generator computes the same rolling features the model sees, **per account,
in chronological order**, and attaches them to each row:

* `amount_to_baseline_ratio`, `zscore_amount` from prior amounts,
* `velocity_1h`, `velocity_24h`, `transactions_last_7d` from prior timestamps,
* `historical_failure_rate`, `historical_anomaly_count`, `history_size`.

Without this the labels would depend on information no row carries — which was
the second half of the same bug.

### Leak-free splitting

| Strategy | Use | Guarantee |
| --- | --- | --- |
| `ENTITY` (default) | Classification and anomaly detection | Every transaction of an account is in exactly one split |
| `TEMPORAL` | Forecasting | Train < validation < test, strictly by time |

`verify_no_leakage()` recomputes the invariant and is called by the training
orchestrator, which **refuses to train** if it fails.

```python
split = split_dataset(rows, strategy=SplitStrategy.ENTITY)
ok, problems = verify_no_leakage(split, SplitStrategy.ENTITY)
if not ok:
    raise ValidationError("dataset split violates the no-leakage contract")
```

Random row-level splitting is never available, because it is the single easiest
way to produce a fraud model that looks excellent and works on nothing.

### Dataset statistics (default parameters)

| Metric | Value |
| --- | --- |
| Rows (120 entities × 120 days) | 31 285 |
| Fraud positive rate | 9.5% |
| Anomaly positive rate | 30.1% |
| Train / validation / test | 18 728 / 6 415 / 6 142 |
| Scenarios represented | 10 |

The fraud rate is far above real-world base rates by design: too few positives
and the supervised model cannot learn anything useful from a synthetic set.

## Generated dataset artefacts

```
var/ai/datasets/synthetic-transactions-1.0.0-seed42.jsonl
```

Each line is one JSON object. Amounts are **strings** (`"1234.56"`), never
floats, so no precision is lost in serialisation.

Registered in `ai_dataset_versions` with:

* `generator`, `seed`, `row_count`, `feature_version`
* `label_distribution`, `scenario_distribution`
* `checksum` (stable proof of reproducibility)
* `is_synthetic = true`
* `notes`: "Synthetic dataset. Not real financial data."

## Real data (production path)

The contracts already support real data; only the generator changes.

```
Core tables ──▶ SqlCoreDataReader ──▶ FeatureBuilder ──▶ model
                (SELECT only, tenant-scoped, bounded)
```

`SqlCoreDataReader` provides:

| Method | Purpose | Bound |
| --- | --- | --- |
| `transactions_for_account` | Per-account history | 5 000 rows max |
| `recent_transactions` | Tenant-wide recent | 5 000 |
| `transaction_by_id` | Single lookup | 1 |
| `account` / `accounts` | Account + balance projections | 5 000 |
| `payments` | Settlement records | 5 000 |
| `reconciliation_items` | Unreconciled items | 5 000 |
| `risk_assessments` | Core risk output | 5 000 |
| `daily_aggregates` | SQL-side aggregation | 365 days |

Every method takes `organization_id` first — enforced by a test that inspects the
signatures — and returns plain dataclasses, never ORM objects. The adapter
contains no `INSERT`, `UPDATE` or `DELETE`; also asserted statically.

## Data minimisation

The projections deliberately exclude:

* holder names, documents, e-mails, phone numbers,
* full addresses,
* card data,
* free-text fields beyond a bounded description length.

Features use no identity columns at all: `FORBIDDEN_FEATURES` lists
`account_id`, `organization_id`, `transaction_id`, `entity_id`,
`counterparty_account_id`, `reference`, `user_id`, and a test asserts none appear
in `FEATURE_NAMES`.

## Retention

| Artefact | Retention |
| --- | --- |
| Dataset snapshots | Permanent (reproducibility) |
| Predictions / explanations | 180 days (recommended) |
| Behavioural profiles | 90 days |
| Tool executions | 1 year (audit) |

Retention is documented, not automated. See
[AI_OPERATIONS](AI_OPERATIONS.md#retention).

## Validation

The pipeline validates before training:

1. `row_count >= ai_min_training_rows` (default 200)
2. fraud positives ≥ 20 and anomaly positives ≥ 20
3. split leakage check passes
4. both classes present in the training split (enforced by `train_random_forest`)

Failure raises a `ValidationError` with the specific numbers, rather than
training on a degenerate dataset and reporting a meaningless metric.

## Related

* [AI_FEATURE_ENGINEERING](AI_FEATURE_ENGINEERING.md)
* [ADR-014 Training strategy](../adr/ADR-014-training-strategy.md)
* [ADR-019 Privacy](../adr/ADR-019-ai-privacy.md)
