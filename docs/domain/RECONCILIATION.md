# RECONCILIATION

## Why reconcile

The ledger says what *we* believe happened. The provider says what *they* paid.
Reconciliation is the discipline of proving those agree — and of classifying,
not hiding, every case where they do not.

## Sources

| Source type | Description |
| --- | --- |
| `PAYMENT_PROVIDER` | Records from a simulated provider |
| `CSV_FILE` | Operator-supplied settlement file |
| `JSON_FILE` | Machine-supplied settlement payload |
| `SETTLEMENT_FILE` | Bank/clearing settlement export |

## Ingestion and normalization

CSV columns required: `external_reference`, `amount`, `currency`, `occurred_at`.
Common aliases are accepted (`reference`, `payment_reference`, `id`, `value`,
`timestamp`, `settled_at`).

Every row is validated before matching:

| Validation | Failure code |
| --- | --- |
| Reference present | `record_missing_reference` |
| Amount present and numeric | `record_missing_amount` / `record_invalid_amount` |
| Amount non-negative | `record_negative_amount` |
| Currency present and ISO-shaped | `record_missing_currency` / `record_invalid_currency` |
| Amount within currency precision | `record_amount_imprecise` |
| Timestamp present and parseable | `record_missing_timestamp` / `record_invalid_timestamp` |
| Timestamp carries a timezone | `record_naive_timestamp` |

A file where **no** row is valid fails with the first concrete error, because
"no valid records" alone is useless to an operator trying to fix their export.

## Matching strategy

The order is strict and deterministic. Ambiguity is **never** resolved
automatically.

### 1. Primary — external identifier

Look up the internal payment by `external_reference`, then by our own
`reference`. An exact hit is a match with confidence `1.000`.

### 2. Secondary — amount + currency + time window

Only attempted when the identifier missed. A candidate must satisfy **all**:

* same currency,
* exact same amount,
* `|internal.created_at − external.occurred_at| ≤ time_tolerance_seconds`.

Then:

| Candidates found | Outcome |
| --- | --- |
| Exactly one | Match, confidence `0.800`, strategy `AMOUNT_TIME_WINDOW` |
| Two or more | `UNDER_REVIEW` — the ambiguity is escalated, never guessed |
| Zero | `MISSING_INTERNAL` |

The "exactly one" rule is the whole point. A naive matcher pairs the first
candidate it finds, silently mis-pairing duplicates that differ only by
timestamp.

### 3. Duplicates

If an external record points at an internal record already consumed by an
earlier record in the same run, it is classified `DUPLICATE` and the internal
record is not consumed twice.

### 4. Residuals

Whatever remains after all external records are processed:

* internal records never matched → `MISSING_EXTERNAL`,
* and totals (`external_total`, `internal_total`) are recorded on the run for
  value-level agreement checks.

## Result classification

| Status | Meaning | Typical action |
| --- | --- | --- |
| `MATCHED` | Amount, currency and identity agree | None |
| `MISMATCHED` | Same identity, different amount or currency | Investigate the delta |
| `MISSING_INTERNAL` | Provider says paid; our books have nothing | Post the missing entry after verifying |
| `MISSING_EXTERNAL` | Our books say paid; provider has nothing | Check for a failed settlement |
| `DUPLICATE` | Same external event delivered twice | None — already accounted |
| `UNDER_REVIEW` | Ambiguous; more than one candidate fits | Human decides |
| `RESOLVED` / `IGNORED` | Manually closed with a note | None |

## Tolerances

| Tolerance | Default | Rationale |
| --- | --- | --- |
| `time_tolerance_seconds` | 300 | Provider timestamps lag or lead by minutes |
| `amount_tolerance` | 0 | Currency amounts must agree exactly unless explicitly widened |

Amount tolerance defaults to **zero** on purpose: a cent of unexplained
difference is a real discrepancy, and widening the tolerance should be a
deliberate, recorded decision.

## Exception management

`POST /reconciliation/items/{id}/resolve` closes an exception with a resolution
status and a mandatory note. Every resolution appends to
`reconciliation_exception_logs` recording:

* the actor,
* the previous and new status,
* the justification,
* the instant.

Nothing is deleted. An exception that was resolved last quarter is still
queryable today, with the reasoning that closed it.

## Run lifecycle

```
PENDING ──▶ RUNNING ──▶ COMPLETED
                  └───▶ FAILED (with error_message)
```

A failing run still persists its failure reason — a reconciliation that crashes
silently is worse than one that reports why.

Each run stores counters (`matched_count`, `mismatched_count`,
`missing_internal_count`, `missing_external_count`, `duplicate_count`,
`review_count`) and a `summary` with the match rate, so dashboards do not have to
re-aggregate items.

## Metrics

```
ledgercore_reconciliation_items_total{status="MATCHED"}
ledgercore_reconciliation_items_total{status="MISMATCHED"}
...
```

Plus an operational KPI in `GET /reports/operations`, which surfaces open
exceptions and unfinished runs.

## Worked example

Internal payments in the window:

| reference | amount | currency | created_at |
| --- | --- | --- | --- |
| PAY-A | 100.00 | BRL | 10:00:12 |
| PAY-B | 250.00 | BRL | 10:05:40 |

External file:

| external_reference | amount | currency | occurred_at |
| --- | --- | --- | --- |
| EXT-1 | 100.00 | BRL | 10:00:15 | → `MATCHED` (identifier) |
| EXT-2 | 250.00 | BRL | 10:06:02 | → `MATCHED` (time window, unique candidate) |
| EXT-3 | 90.00 | BRL | 10:10:00 | → `MISSING_INTERNAL` |

If `EXT-3` had matched two internal candidates on amount and window, it would
have become `UNDER_REVIEW` and awaited a human.

## Limitations

* Matching is **not** fuzzy on references (no edit distance). A typo in an
  external reference falls through to the amount/window strategy, and to
  `MISSING_INTERNAL` if that also fails.
* Only payments participate as internal records. Reconciling arbitrary ledger
  entries is future work.
* No automatic correction of discrepancies: the system classifies, a human
  decides. That is deliberate — an automated "fix" on a financial discrepancy is
  how books get corrupted.

## Related

* [DOMAIN_MODEL](DOMAIN_MODEL.md)
* [API_REFERENCE](../api/API_REFERENCE.md#reconciliation)
