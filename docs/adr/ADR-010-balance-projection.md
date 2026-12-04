# ADR-010 — Balance Projection Strategy

**Status:** Accepted
**Date:** 2026-12-03
**Deciders:** Database Architect, Financial Systems Engineer, Reliability Engineer

## Context

Two different questions look like one:

1. *What does the ledger say this account holds?* — an accounting fact, derived
   from journal entries.
2. *How much can this customer spend right now?* — an operational fact, which
   subtracts funds held by reservations and administratively blocked amounts,
   neither of which is an accounting entry.

Answering the second by scanning journal entries on every request is correct but
slow. Answering it by trusting a mutable `balance` column is fast but wrong — it
becomes the source of truth and drifts.

## Decision

Maintain a **balance projection** that is explicitly derived and verifiable,
never authoritative.

### Two layers

| Layer | Table | Authority |
| --- | --- | --- |
| Accounting truth | `journal_entries` | **Source of truth** |
| Ledger projection | `account_balances` | Cache of debit/credit totals per ledger account |
| Operational projection | `customer_balances` | What is spendable now |

```
customer_balances
  ledger_balance     -- mirror of the ledger natural balance
  reserved_amount    -- held by ACTIVE reservations
  blocked_amount     -- administrative hold
  pending_amount     -- incoming value not yet settled
  available_balance  -- derived
```

### The derived field is enforced by the database

```sql
CONSTRAINT customer_available_consistent
  CHECK (available_balance = ledger_balance - reserved_amount - blocked_amount)
```

The projection **cannot** drift silently between its own inputs. A bug that
computes `available` inconsistently fails at write time rather than corrupting a
customer's view of their money.

### Updates are atomic and serialized

```python
row = ensure(account, for_update=True)      # SELECT ... FOR UPDATE
row.ledger_balance += ledger_delta
row.reserved_amount += reserved_delta
row.available_balance = row.ledger_balance - row.reserved_amount - row.blocked_amount
```

Locking the row before recomputing is what makes concurrent transfers safe: two
parallel debits serialize, and the second sees the first's committed effect.

### Rebuildability

`LedgerService.compute_balance_from_entries()` and
`AdministrationService.reconciliation_of_balances()` recompute the balance from
journal entries and compare. Three exposed checks:

| Check | Endpoint | Frequency |
| --- | --- | --- |
| Projection vs ledger, per account | `GET /admin/integrity/balances` | Daily |
| Accounting equation | `GET /ledger/integrity` | Daily / CI |
| Per-account verification | `GET /accounts/{id}/verify-balance` | On demand |

A mismatch is **reported, never auto-corrected**: silent repair would hide the
bug that caused it.

## Consequences

**Positive**

* Reads are O(1) instead of aggregating entries.
* The projection is provably rebuildable from the journal of record.
* Reservations and blocks are modelled as operational state, not fake accounting
  entries.
* Concurrency control has a single, explicit choke point.

**Negative**

* Dual writes: every posting updates entries *and* the projection, in the same
  transaction. A missed update is possible if a new code path forgets.
  Mitigated by the single `BalanceService.apply` entry point and by the daily
  drift check.
* The projection is a cache with a correctness burden; the CHECK constraint and
  the rebuild test keep it honest.

**Neutral**

* `balance_history` records every projection movement, giving a second trail
  independent of journal entries.

## Why not compute on read

At the measured baseline, an account statement (which aggregates entries) takes
~12 ms versus ~9 ms for a balance read. Under 20 concurrent users, an
entry-aggregation on every balance check would dominate the database's CPU. The
projection exists for that reason, and its correctness is continuously proven
rather than assumed.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Always aggregate entries | Correct but too slow at read-heavy loads; makes the hot path O(entries) |
| Materialized view refreshed periodically | Stale balances in a financial API are unacceptable |
| Redis as the balance cache | Not durable, not transactional with the ledger; unacceptable for money |
| Single mutable balance column | Loses the ability to reconstruct and to detect drift |
| Event-sourced projection only | Valid, but adds a rebuild pipeline; the ledger already provides the source |

## Compliance

* `src/ledgercore/modules/balances/` — model and service.
* `src/ledgercore/modules/accounts/service.py` — statement and verification.
* `src/ledgercore/modules/administration/service.py` — drift reports.
* Tests: `test_reservation_reduces_available_not_ledger`,
  `test_balance_projection_tracks_postings`,
  `test_rebuild_from_entries_matches_projection`,
  `test_balance_reconciliation_report`, and the concurrency suite's
  conservation and overdraw tests.
* `GET /admin/integrity/balances` returns `consistent: true` in the e2e run.
