# ADR-008 — Transactional Outbox

**Status:** Accepted
**Date:** 2026-12-03
**Deciders:** Backend Lead, Reliability Engineer, Principal Architect

## Context

Domain events must reliably follow committed business facts:

* `transaction.completed` must be published **if and only if** the transaction
  committed.
* `payment.settled`, `reservation.expired`, `risk.assessed` and
  `reconciliation.completed` drive downstream behaviour.

The naive approach — publish to a broker inside the business transaction — has a
fatal gap: the broker write and the database commit are two systems. If the
broker succeeds and the commit fails, a phantom event is published. If the commit
succeeds and the broker fails, the event is lost.

## Decision

Implement the **transactional outbox** pattern, entirely inside PostgreSQL.

### Write path

`enqueue_event(session, …)` is called **inside** the business transaction. The
event row commits atomically with the state change it describes — or not at all.

### Relay

`OutboxPublisher` claims a batch with:

```sql
SELECT * FROM outbox_events
WHERE status IN ('PENDING','FAILED') AND available_at <= now()
ORDER BY sequence NULLS LAST, created_at
LIMIT :batch
FOR UPDATE SKIP LOCKED;
```

`SKIP LOCKED` lets several worker processes drain the queue without blocking each
other and without double-processing.

### Delivery semantics

**At-least-once.** On success the event becomes `PUBLISHED`. On failure,
`attempts++`, exponential backoff (`2s → 300s`), and after
`max_attempts` the event moves to `dead_letter_events`, replayable.

### Consumer idempotency

`inbox_events` has `UNIQUE (consumer, event_id)`. Handlers check before acting,
and the constraint is the final arbiter if two workers race. A duplicate delivery
therefore produces no second side effect.

### Honest naming

This is **not** exactly-once. Exactly-once end-to-end delivery requires
cooperation from the consumer's storage, which a generic handler does not
guarantee. The system claims at-least-once with idempotent consumers, which is
both true and sufficient.

## Consequences

**Positive**

* No phantom events: an uncommitted business fact has no event.
* No lost events: a committed fact always has its event row.
* No broker dependency: the outbox relay can deliver in-process, to a log, or to
  a future message broker without changing the write path.
* Backpressure is visible: `outbox_backlog` and `oldest_pending_age_seconds` are
  first-class metrics.
* Dead letters make failures recoverable instead of terminal.

**Negative**

* Polling adds latency (default 1 s) compared to direct publish.
* The claim query is a hot spot under extreme throughput (mitigated by
  `SKIP LOCKED` and batching).
* `outbox_events` and `inbox_events` grow quickly and need retention policies.
* Ordering is only guaranteed per aggregate within a batch, not globally.

**Neutral**

* The `sequence` column gives a stable, roughly-FIFO ordering for the claim.

## Why not listen/notify or logical replication

* `LISTEN/NOTIFY` is not durable across disconnects and has payload size limits.
* Logical replication (`pg_logical`) is the right answer at higher scale — it
  removes polling latency and claim contention — but adds operational complexity
  (replication slots, a consumer process, monitoring). It is documented as future
  work, not claimed.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Publish inside the transaction to a broker | Two commits, no atomicity — phantom or lost events |
| Publish after commit, best-effort | A crash between commit and publish loses the event silently |
| Two-phase commit across DB and broker | Not supported by common brokers; heavy and fragile |
| CDC from the WAL | Requires external infrastructure; overshoot for a single-node design |
| Synchronous in-transaction handlers | Turns a downstream failure into a rollback of a legitimate business fact |

## Compliance

* `src/ledgercore/shared/events/` — models, envelope, relay.
* `src/ledgercore/workers/` — supervision loops, handler registry, inbox dedup.
* `docs/architecture/ARCHITECTURE.md#event-flow` — the pipeline diagram.
* Tests: `tests/integration/test_outbox_analytics_admin.py` (claim, retry,
  dead-letter, replay, backlog) and `tests/integration/test_workers.py` (handler
  dedup, relay end-to-end, redelivery does not duplicate side effects).
