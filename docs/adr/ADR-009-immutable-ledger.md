# ADR-009 — Immutable Ledger

**Status:** Accepted
**Date:** 2026-12-03
**Deciders:** Financial Systems Engineer, Database Architect, Security Engineer

## Context

An auditable ledger must be able to prove that what it says today is what
happened. That is impossible if posted entries can be edited or deleted — by the
application, by a bug, by a well-meaning operator with `psql`, or by an attacker
with database credentials.

Application-level discipline ("we never update postings") is not a guarantee. It
is a convention that holds until someone writes a migration script.

## Decision

Make posted financial history **immutable at the database level**, enforced by
triggers, and correct mistakes only through **compensating entries**.

### Guarantees installed by migration `0002_ledger_guards`

| Object | Trigger | Guarantee |
| --- | --- | --- |
| `journal_entries` | `trg_journal_entries_no_update` / `_no_delete` | Append-only: `UPDATE`/`DELETE` raise `restrict_violation` |
| `journals` | `trg_journals_guard_update` | Monetary fields, number, currency, organization and posted time are frozen; the only allowed state change is `POSTED → REVERSED` |
| `journals` | `trg_journals_guard_delete` | Posted journals cannot be deleted |
| `audit_logs` | `trg_audit_logs_no_update` / `_no_delete` | Append-only |
| `account_balances` | `trg_account_balances_non_negative` | Impossible totals rejected |
| `journal_entries` | `trg_journal_entries_balanced` (deferred) | Any inserted journal is verified at `COMMIT` |

The DDL lives in `src/ledgercore/shared/database/guards.py`, so the migration and
the test-schema bootstrap execute **identical** statements. The tested schema
cannot drift from the deployed one.

### Correction path

```
original journal (POSTED)
        │
        ├── reversal journal (REVERSAL) ── mirrors the original
        │
        └── status → REVERSED   (reversed_by_journal_id set)

then post the correct entry as a new, separate journal
```

Nothing is erased. A reader can always reconstruct: what was recorded, that it
was reversed, by which journal, at what time, and why (the reason string).

### Partial reversals

Line amounts are capped per account at the requested amount. Because the cap is
applied to every line of the original, the mirror stays balanced by construction.
The original remains `POSTED` until the cumulative reversed amount equals its
total.

## Consequences

**Positive**

* Tamper-evident by construction: history is physically unmodifiable.
* An attacker with application credentials cannot rewrite the books.
* Disputes are resolvable years later with full provenance.
* The audit chain (hash-linked) plus append-only triggers give
  defence in depth.

**Negative**

* Mistakes require a compensating entry, which is more work than an `UPDATE`.
  That friction is the point.
* Test teardown cannot `DELETE` postings; tests use schema truncation with a
  cascade that drops the tables rather than deleting rows.
* Storage only grows. Retention means archival, not deletion.

**Neutral**

* `REVERSED` is the only legal mutation of a posted journal, which is what makes
  the reversal link itself immutable-by-omission (it can be set once).

## Verification

```bash
python scripts/verify_db_guards.py
```

```
[PASS] journal_entries UPDATE is forbidden
[PASS] journal_entries DELETE is forbidden
[PASS] posted journal monetary fields are frozen
[PASS] posted journal DELETE is forbidden
[PASS] audit_logs UPDATE is forbidden
[PASS] audit_logs DELETE is forbidden
[PASS] unbalanced journal rejected at commit
[PASS] negative balance totals rejected
...
10/10 guard checks passed
```

Also asserted in `tests/integration/test_ledger.py::TestImmutability`.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Application-level discipline only | Not a guarantee; one script or one bug defeats it |
| Soft delete (`deleted_at`) | Still allows amount mutation; readers must remember to filter; the row is no longer a faithful record |
| Event sourcing with rebuild | Strong, but adds projection complexity and does not prevent a bad event from being appended |
| Append-only tables with no reversal support | Leaves no correction path, pushing operators to hack around it |
| Blockchain anchoring | External immutability is unnecessary here and adds cost and latency |

## Trade-off accepted

Immutability makes the system less convenient to operate. That inconvenience is
deliberate: in a ledger, convenient mutation is the defect, not the feature.

## Compliance

* `migrations/versions/0002_ledger_guards.py`
* `src/ledgercore/shared/database/guards.py`
* `src/ledgercore/modules/ledger/service.py` — `post_journal`, `post_reversal`
* `src/ledgercore/modules/reversals/service.py` — business-level reversal
* `docs/domain/ACCOUNTING_MODEL.md#reversals`
