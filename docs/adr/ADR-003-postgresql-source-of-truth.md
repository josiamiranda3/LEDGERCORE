# ADR-003 — PostgreSQL as Source of Truth

**Status:** Accepted
**Date:** 2026-12-03
**Deciders:** Database Architect, Reliability Engineer, Backend Lead

## Context

Financial correctness depends on a store that provides:

* multi-row atomicity,
* isolation between concurrent writers,
* durable commits,
* referential integrity,
* the ability to express constraints (balance equations, amounts > 0, unique
  idempotency keys) *in the database itself*.

Redis is available and useful, but it is a cache/coordination store: it can lose
data on restart, it has no cross-key transactions, and its constraints are
advisory.

## Decision

**PostgreSQL is the single source of truth for all financial state.**

* Every journal, entry, transaction, balance projection, reservation, payment,
  risk assessment and audit record lives in PostgreSQL.
* Redis is used only for: shared rate-limit counters and short-lived
  coordination. It is **never** the authority for balances, idempotency or
  duplicate prevention.
* Services never `commit()`. They `flush()` and the caller owns the transaction
  boundary, so a business operation and its journal commit together.

## Consequences

**Positive**

* One durability boundary: if the commit succeeded, the journal, the balance
  projection, the transaction state, the outbox event and the audit entry are
  all durable.
* Constraints are enforced against *any* writer, including a human with `psql`.
* Standard, well-understood backup/restore and point-in-time recovery.
* PostgreSQL's `SELECT … FOR UPDATE`, `SKIP LOCKED`, `ON CONFLICT` and
  `NUMERIC` give exactly the primitives this domain needs.

**Negative**

* A single database is a scale ceiling for writes. Mitigated by the projection
  table for reads and documented partitioning strategies.
* Redis outages remove shared rate limiting (degrades to per-process; fails open
  by design).
* Vertical scaling is the primary lever; horizontal requires partitioning.

**Neutral**

* The database becomes a hard dependency for startup. Handled by the container
  entrypoint waiting for readiness and by `/ready` gating traffic.

## Redis degradation policy

```python
# RateLimitMiddleware
if self._redis is not None:
    try:
        ...  # Redis token bucket
    except Exception:
        self._redis = None   # fall back to per-process window
```

Rate limiting protects availability, so it must never become the outage itself.
Idempotency, by contrast, is **only** in PostgreSQL — there is no Redis fallback
path that could allow a duplicate money movement.

## Transaction boundary rule

```python
# A service
session.add(journal); session.flush()      # no commit

# The caller (router / worker)
service.do_business_logic()
session.commit()                            # one atomic unit
```

This makes composition possible — a capture that consumes a reservation *and*
writes an audit entry — and makes rollback semantics obvious.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Redis for idempotency keys | Not durable; a restart can allow duplicate money movement |
| MySQL / MariaDB | PostgreSQL's `SKIP LOCKED`, deferred constraint triggers, JSONB and `NUMERIC` behaviour are stronger for this workload |
| Event store as primary | Powerful but adds reconstruction complexity; the ledger already provides the audit trail |
| Distributed SQL (CockroachDB/Yugabyte) | Valuable at scale, unnecessary complexity here; the design would port conceptually |

## Compliance

* `src/ledgercore/shared/database/__init__.py` — engine, session factory,
  transaction scoping, timeouts.
* Connection settings: `statement_timeout=15s`, `lock_timeout=5s`,
  `idle_in_transaction_session_timeout=60s`, `timezone=UTC`.
* Verified by the concurrency suite, which runs independent sessions against real
  PostgreSQL rather than mocks.
