# ADR-006 — Multi-Currency Accounting

**Status:** Accepted
**Date:** 2026-12-03
**Deciders:** Financial Systems Engineer, Data Engineer, Principal Architect

## Context

LEDGERCORE supports accounts denominated in different currencies, FX conversion
with spread and fees, and consolidated reporting in a functional currency (BRL).

Three problems must be solved simultaneously:

1. **Precision varies by currency** — JPY has 0 decimals, KWD 3, BTC 8.
2. **Amounts in different currencies are not comparable** — `10 BRL + 10 USD`
   is meaningless without a rate and a moment.
3. **A journal must balance** — but a single journal cannot span currencies
   without an implicit conversion rate that would silently distort the books.

## Decision

### 1. One currency per journal

All entries of a journal share one currency. Cross-currency value movement is
represented by **two (or more) single-currency journals** linked to the same
transaction, each balanced independently.

### 2. Functional currency on every entry

Every entry stores both the transaction amount and its functional-currency
equivalent:

```
amount              NUMERIC(38,12)   -- transaction currency
currency            VARCHAR(3)
functional_amount   NUMERIC(38,12)   -- functional currency
functional_currency VARCHAR(3)
exchange_rate       NUMERIC(38,18)
```

A journal must balance in **both**. This is what makes consolidated reports
reconcilable rather than approximate.

### 3. FX position accounts

Each traded currency gets its own `1050 FX Position` account, provisioned lazily.
Holding foreign currency is inventory (ASSET), so conversions move value between
positions rather than conjuring it.

### 4. Immutable rate history

`exchange_rates` is append-only. A conversion records the exact rate, its
source, and the quotation moment, so a historical conversion can always be
explained.

### 5. Frozen quotes

`POST /exchange/quotes` freezes rate + spread + fee + rounding for the quote's
lifetime. What the customer was shown is what executes.

## Consequences

**Positive**

* Every journal is internally consistent — no journal needs a hidden rate to
  balance.
* Consolidated reports reconcile with source records by construction.
* Historical conversions remain explainable after rates change.
* Per-currency precision is enforced end to end.

**Negative**

* A conversion writes two or three journals instead of one, and reporting must
  group by currency rather than sum globally.
* Position accounts require provisioning logic per currency (implemented lazily).
* Calculating the "true" economic result of an FX operation requires reading the
  paired journals, not a single row.

**Neutral**

* Unrealised revaluation at period end is **not** implemented. That requires a
  defined accounting policy and a revaluation job; claiming it without doing it
  would be worse than omitting it.

## Worked example — BRL → USD conversion

Customer converts BRL 1 000 at 5.42, giving 184.50 USD.

```
Leg 1 (BRL):
  DEBIT   2010/Alice           1000.00 BRL
  CREDIT  1050/FX Position     1000.00 BRL

Leg 2 (USD):
  DEBIT   1050/FX Position      184.50 USD
  CREDIT  2020/USD Account      184.50 USD
```

Each leg balances in its own currency. The economic link is the shared
`reference_id` (transaction) and `metadata.quote_id`, with `applied_rate` on
both. Traceability is complete: original amount, target amount, rate, spread,
fee, source and quotation time.

## Triangulation

When a direct pair is unavailable, the service derives a cross rate through the
functional currency, recording both leg ids in the synthetic rate's metadata.
The derivation is therefore auditable rather than invisible.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Single journal with mixed-currency lines | Cannot balance without an implicit rate baked into the lines; violates the accounting equation's meaning |
| Store only functional amounts | Loses the original currency, making disputes unresolvable |
| Store only original amounts | Consolidated reporting becomes impossible without re-fetching historical rates |
| Separate FX service/database | Premature; the monolith keeps FX inside one transaction boundary |
| Mutable rate table (overwrite on update) | Destroys the ability to explain past conversions |

## Compliance

* `src/ledgercore/modules/currencies/` — models, service, FX execution.
* `docs/domain/MULTI_CURRENCY.md` — mechanics and worked examples.
* Tests: `tests/integration/test_fx_reconciliation.py` — 23 tests including rate
  resolution, quote freezing, expiry, and journal balance per leg.
* `tests/integration/test_ledger.py::test_rejects_mixed_currencies_in_one_journal`
  enforces the one-currency rule.
