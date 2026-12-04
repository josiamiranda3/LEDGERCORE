# AI_BEHAVIORAL_ANALYTICS

## Scope discipline

This module analyses **operational patterns**, never people.

| It does | It does not |
| --- | --- |
| Measure transaction amounts, counts, timing | Infer age, gender, income, occupation |
| Compare activity across windows | Score creditworthiness |
| Detect sudden behavioural change | Predict personal intent |
| Describe currency and type mix | Build a demographic profile |
| Report deviations with confidence | Draw conclusions from thin data |

A test asserts the profile indicators contain no personal-attribute keys:

```python
forbidden = {"age", "gender", "income", "occupation", "nationality"}
assert not (set(profile.indicators) & forbidden)
```

## Windows

| Window | Lookback | Use |
| --- | --- | --- |
| `1h` | 1 hour | Burst detection |
| `24h` | 24 hours | Daily pattern |
| `7d` | 7 days | Weekly rhythm |
| `30d` | 30 days | Baseline |

Configurable via `ai_behavior_windows` (default `"1h,24h,7d,30d"`). Unknown
windows are dropped rather than extrapolated.

## Profile contents

| Field | Meaning |
| --- | --- |
| `transaction_count` | Operations in the window |
| `total_volume` | Sum (same currency only) |
| `mean_amount`, `median_amount` | Central tendency |
| `stddev_amount` | Dispersion |
| `p95_amount`, `max_amount` | Tail behaviour |
| `velocity_per_hour` | Throughput |
| `indicators.by_type` | Type distribution |
| `indicators.by_currency` | Currency distribution |
| `indicators.active_hours` | Which hours are used |
| `indicators.failure_count`, `failure_ratio` | Reliability |
| `indicators.distinct_counterparties` | Breadth |
| `indicators.night_ratio` | Off-hours share |
| `deviation_from_baseline` | Change vs the 30d window |
| `confidence`, `is_reliable` | How much to trust it |
| `explanation` | Plain-language summary |

Everything is computed with `statistics` and plain arithmetic on `Decimal`-derived
floats. No external time-series library is needed at this scale.

## The reliability rule

```python
reliable = len(rows) >= min_transactions      # default 10
confidence = min(1.0, len(rows) / min_transactions)
```

Below the threshold:

```json
{
  "is_reliable": false,
  "confidence": 0.3,
  "explanation": "3 transactions in the last 24h ... Insufficient volume (3 < 10); treat these figures as indicative only."
}
```

This is the single most important design decision in the module. Reporting a
"behavioural change" derived from two transactions is worse than reporting
nothing, because it manufactures false confidence in an analyst who is about to
make a decision.

## Deviation detection

```python
change = (recent.total_volume − baseline.total_volume) / baseline.total_volume
```

| Deviation | Interpretation |
| --- | --- |
| < 60% | Within normal variation; reported but not flagged |
| ≥ 60% | `NOTABLE_DEVIATION`; surfaced by the anomalies endpoint |

The anomalies endpoint returns only profiles that are **both** reliable and above
the threshold:

```python
flagged = [
    profile for profile in profiles
    if profile.is_reliable
    and profile.deviation_from_baseline is not None
    and abs(float(profile.deviation_from_baseline)) >= NOTABLE_DEVIATION
]
```

Sorted by magnitude, so the most significant change comes first.

If the baseline has no volume or is itself unreliable, the comparison returns
`(None, "Insufficient baseline history to compare.")` rather than a misleading
percentage.

## Comparison semantics

A `24h` profile is compared against the `30d` baseline, not against the previous
`24h`. Comparing adjacent days measures day-to-day noise; comparing against the
month-long norm measures actual deviation. The window used as baseline is
recorded in the explanation.

## Persistence

`ai_behavioral_profiles` holds one row per `(account, window, window_end)`:

```sql
UNIQUE (organization_id, account_id, window_name, window_end)
```

`window_name` rather than `window` because `window` is a reserved word in
PostgreSQL — a real bug caught by a migration failure.

Profiles are recomputed on demand (`GET /ai/behavior/accounts/{id}`) and can be
refreshed by a scheduled job. No job is scheduled by default.

## API

| Endpoint | Purpose |
| --- | --- |
| `GET /api/v1/ai/behavior/accounts/{account_id}` | All windows for one account |
| `GET /api/v1/ai/behavior/accounts/{account_id}/anomalies` | Flagged deviations |
| `GET /api/v1/ai/behavior/indicators` | Tenant-wide flagged deviations |

All require `account:read`; all are tenant-scoped; an account from another tenant
returns `404`, not `403`.

## Relationship to the fraud detector

The two are complementary but independent:

| Fraud detector | Behavioural analytics |
| --- | --- |
| Per transaction | Per account |
| "Is this operation unusual?" | "Has this account's behaviour changed?" |
| Rules + ML | Statistics |
| Produces a risk score | Produces an operational profile |

The behavioural profile can *inform* a risk rule (`historical_failure_rate`,
`velocity_1h` feed the feature vector), but the reverse is not true: a fraud score
never changes a behavioural profile.

## Worked example

Account with 40 transactions in the last 30 days averaging R$ 120, and 6
transactions in the last 24h totalling R$ 4 800:

```
30d profile: count=40, volume=4800, median=115, velocity=0.056/h
24h profile: count=6,  volume=4800, median=800, velocity=0.25/h
deviation:   +0.00% of 30d volume in one day
```

The volume matches the monthly total, which is anomalous in *concentration* even
though no single transaction is large. The explanation says exactly that:

> "Volume increased 0.0% from the 30d baseline to the 24h window."

…plus the reliability note. An analyst reads "the entire month's volume in one
day" and investigates.

## Limitations

| Limitation | Consequence |
| --- | --- |
| Single-currency profiles | An account trading in three currencies gets three profiles |
| No seasonality model | A predictable monthly pattern registers as deviation |
| Statistics only | No learned baseline per account segment |
| Hour-granularity timestamp | A burst within seconds looks like one transaction |
| No cross-account correlation | Cannot detect coordinated activity across accounts |

The last one is the most significant: real fraud frequently involves several
accounts acting together. Detecting that needs graph analysis, which is not
implemented.

## Related

* [AI_FEATURE_ENGINEERING](AI_FEATURE_ENGINEERING.md) — the per-transaction view
* [AI_OVERVIEW](AI_OVERVIEW.md)
