# AI_FEATURE_ENGINEERING

## The contract

`FEATURE_VERSION = "1.0.0"` and 27 named features, in fixed order. Both are
persisted with every model and every prediction, so a score can always be traced
back to the exact feature definition that produced it.

```python
FEATURE_NAMES = (
    "amount", "log_amount", "amount_to_baseline_ratio", "zscore_amount",
    "minutes_since_previous", "log_minutes_since_previous",
    "velocity_1h", "velocity_24h", "transactions_last_7d", "count_deviation",
    "hour_of_day", "is_night", "is_weekend", "day_of_month",
    "currency_is_brl", "currency_is_usd", "currency_is_eur",
    "type_is_transfer", "type_is_payment", "type_is_withdrawal",
    "is_round_amount", "is_just_below_threshold",
    "historical_anomaly_count", "historical_failure_rate",
    "description_length", "history_size", "account_age_days",
)
```

A model trained on a different contract is **refused at load time**:

```python
if declared != FEATURE_NAMES:
    raise ValueError("model was trained with a different feature contract")
```

Predicting with mismatched features produces confident nonsense, which is worse
than no prediction.

## Grouping

| Group | Features | Why |
| --- | --- | --- |
| Amount | `amount`, `log_amount` | Raw magnitude; log tames the long tail |
| Deviation | `amount_to_baseline_ratio`, `zscore_amount` | What matters is unusualness, not size |
| Velocity | `velocity_1h`, `velocity_24h`, `transactions_last_7d`, `count_deviation` | Burst detection |
| Timing | `minutes_since_previous`, `log_minutes_since_previous`, `hour_of_day`, `is_night`, `is_weekend`, `day_of_month` | Temporal patterning |
| Currency | `currency_is_brl`, `_usd`, `_eur` | One-hot; no ordinal meaning |
| Type | `type_is_transfer`, `_payment`, `_withdrawal` | One-hot |
| Pattern | `is_round_amount`, `is_just_below_threshold` | Structuring signals |
| History | `historical_anomaly_count`, `historical_failure_rate`, `history_size`, `account_age_days` | The account's own track record |
| Text | `description_length` | Length only — never content |

## Why these and not identity

`FORBIDDEN_FEATURES` excludes `account_id`, `organization_id`,
`transaction_id`, `entity_id`, `counterparty_account_id`, `reference` and
`user_id`.

Two reasons:

1. **Memorisation.** A tree can split on an identifier and effectively look up
   its training answer. On a new account that branch is dead weight.
2. **Privacy.** An identifier is a re-identification vector and has no
   behavioural meaning.

A test asserts none of them appears in `FEATURE_NAMES`.

## Leakage control

The single most important property: **a feature may only use data that existed
before the transaction being scored.**

### How it is enforced

`FeatureBuilder` is stateful. `build()` reads the accumulated history;
`observe()` appends *after* the vector is produced:

```python
for transaction in sorted(series, key=lambda t: t.created_at):
    vector = builder.build(transaction)   # sees only earlier rows
    builder.observe(transaction)          # becomes history for the next one
```

At scoring time the history is loaded with a hard upper bound:

```python
history = reader.transactions_for_account(..., until=transaction.created_at)
strict_prior = [t for t in history if t.created_at < transaction.created_at]
```

Strictly less than, so a transaction can never see itself.

### How it is verified

`assert_no_future_leakage()` builds features twice — on the full series and on a
truncated prefix — and asserts the shared prefix is identical. Any feature that
peeked forward would differ.

```python
ok, problems = assert_no_future_leakage(transactions)
assert ok, problems
```

This runs as a unit test, not as a production check, because it is O(n log n).

## Missing-value policy

`MISSING_SENTINEL = -1.0` marks "unknown", distinct from `0.0` which is a real
value. A rule must not fire because data is absent, and a model can learn that
`-1.0` means "no history yet" rather than "zero".

| Situation | Result |
| --- | --- |
| No prior transactions | `amount_to_baseline_ratio = -1.0`, `history_size = 0` |
| One prior transaction | Baseline = that value, `zscore = 0.0` (no variance estimable) |
| No previous transaction | `minutes_since_previous = -1.0` |
| Unknown account age | `account_age_days = -1.0` |

Verified by `test_missing_history_uses_the_sentinel` and
`test_missing_values_never_trigger_rules`.

## Money handling

Domain amounts are `Decimal`; features are `float`. The conversion is explicit
and happens in one place:

```python
amount = float(transaction.amount)          # explicit boundary crossing
values = tuple(float(raw[name]) for name in FEATURE_NAMES)
```

Nothing in this module writes a monetary value back to the core, so the core's
`Decimal` guarantee is unaffected. The rule: **Decimal for money, float only for
model inputs**, and the crossing point is named and documented.

## Deterministic engineered signals

### `is_round_amount`

```python
if amount < 1000 or amount != int(amount): return 0.0
count trailing zeros; return 1.0 if >= 3
```

`5000.00` → 1.0, `1234.00` → 0.0. A prior version used a normalising loop that
never produced the flag; the test suite caught it.

### `is_just_below_threshold`

```python
for threshold in (1000, 5000, 10000, 50000):
    if 0 < threshold - amount <= max(50, threshold * 0.03): return 1.0
```

This is the structuring signal: `4995` scores 1.0, `4500` scores 0.0.

## Behavioural API (real-time path)

The same concepts are exposed per account through
`BehavioralIntelligenceService`, which computes windowed profiles (1h, 24h, 7d,
30d) over real core data:

| Field | Meaning |
| --- | --- |
| `transaction_count`, `total_volume` | Activity in the window |
| `mean_amount`, `median_amount`, `stddev_amount`, `p95_amount`, `max_amount` | Distribution |
| `velocity_per_hour` | Throughput |
| `indicators.by_type`, `by_currency`, `active_hours` | Composition |
| `indicators.failure_ratio`, `night_ratio`, `distinct_counterparties` | Behaviour |
| `deviation_from_baseline` | Change vs the 30d window |
| `is_reliable`, `confidence` | Whether there is enough data to say anything |

`is_reliable` is `False` below `ai_behavior_min_transactions` (default 10), and
the API then says the figures are indicative only. Reporting a "behavioural
change" from two data points is noise dressed as insight.

## Performance

Building 27 features for one transaction is a few microseconds of arithmetic plus
one indexed history query. Measured on the development machine: single-transaction
scoring end-to-end (including rules, model inference, SHAP and persistence) is
**tens of milliseconds**; see [AI_OPERATIONS](AI_OPERATIONS.md) for the numbers.

The history query is bounded at 500 rows for the ratio/zscore window and 2 000
for the behavioural service, so feature engineering is O(1) in database terms
regardless of how much history an account has.

## Extending the contract

Adding a feature requires:

1. Append to `FEATURE_NAMES` (never reorder: order is the contract).
2. Bump `FEATURE_VERSION`.
3. Add the computation in both `build_feature_vector` and `_row_feature`.
4. Retrain — old artefacts are refused automatically by the contract check.
5. Update this document.

Reordering is a breaking change precisely because a positional contract cannot
detect a subtle permutation.

## Related

* [AI_DATA_PIPELINE](AI_DATA_PIPELINE.md) — how rows are produced
* [AI_FRAUD_DETECTION](AI_FRAUD_DETECTION.md) — how features are consumed
