# ADR-002 — Double-Entry Accounting

**Status:** Accepted
**Date:** 2026-12-03
**Deciders:** Financial Systems Engineer, Principal Architect, Data Engineer

## Context

A financial core must answer two questions with certainty:

1. *What is the balance of this account?*
2. *Why is it that balance?*

A mutable `balance` column answers the first and destroys the second. It also
makes reconciliation with external statements impossible and turns every bug
into an unrecoverable discrepancy.

## Decision

Adopt **double-entry bookkeeping** as the only way value moves.

* Every financial operation posts a **journal** with ≥ 2 **entries**.
* `Σ debits = Σ credits`, in the transaction currency **and** in the functional
  currency.
* Balances are **projections** derived from entries, never the source of truth.
* The meaning of a debit or credit comes from the **account class**, not from an
  intuition about money moving.

### Enforcement in three layers

1. **Service** — `LedgerService._validate_lines` computes totals and refuses to
   persist an imbalance.
2. **Database CHECK** — `status = 'POSTED' ⇒ total_debit = total_credit`
   (and the functional-currency equivalent).
3. **Deferred constraint trigger** — re-verifies at `COMMIT`, catching writes
   that bypass the application.

## Consequences

**Positive**

* Every balance is explainable by replaying its entries.
* Errors are correctable through compensating entries, never by editing history.
* External reconciliation has a proper counterpart to match against.
* Fraud and bugs leave a trail.

**Negative**

* More rows: a transfer writes two entries, a payment capture/settlement writes
  five. Storage and write amplification are real costs, accepted for correctness.
* Every developer must understand accounting. Mitigated by documentation and by
  a chart of accounts that declares class and nature explicitly.
* Queries are heavier than reading a single balance column. Mitigated by the
  `account_balances` projection.

**Neutral**

* The chart of accounts is a first-class artefact, provisioned per tenant and
  extended per currency for FX positions.

## The modelling trap this avoids

A customer deposit is a **liability** of the institution: we owe the customer.
An internal transfer between two customers therefore moves *no asset*:

```
DEBIT  customer A  (liability ↓ — we owe A less)
CREDIT customer B  (liability ↑ — we owe B more)
```

Modelling it as `DEBIT cash / CREDIT customer` would break the balance sheet on
every internal transfer. Deriving the natural side from the class makes this
impossible to get wrong at the call site.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Mutable balance column | No audit trail; unrecoverable drift; cannot reconcile |
| Single-entry ledger with an audit log | The log documents what happened but cannot prove the books balance |
| Event sourcing with balance projections | Conceptually compatible, but adds reconstruction complexity without strengthening the core guarantee |
| Triple-entry / blockchain | Overkill; no external party requires shared immutability here |

## Compliance

* `docs/domain/ACCOUNTING_MODEL.md` — rules, chart of accounts, worked examples.
* `src/ledgercore/modules/ledger/service.py` — the single write path.
* Tests: `tests/integration/test_ledger.py` (23 tests), plus the commit-time
  trigger verified by `scripts/verify_db_guards.py`.
* `GET /ledger/integrity` and `python -m ledgercore.cli check` audit it in
  production.
