# ADR-013 — Asynchronous AI Processing

**Status:** Accepted
**Date:** 2026-12-04
**Deciders:** Backend Engineer, Reliability Engineer, MLOps Engineer

## Context

Scoring every transaction synchronously would put a 15–100 ms ML operation (plus
SHAP) inside the money path, multiplying the tail latency of a transfer and
coupling its outcome to model availability.

## Decision

Process intelligence **asynchronously**, consuming the existing transactional
outbox.

1. The core writes `transaction.completed` in the same commit as the business fact.
2. `IntelligenceWorker` claims events with `SELECT … FOR UPDATE SKIP LOCKED`.
3. Each event is handled idempotently, recorded in `inbox_events`.
4. Failures retry with a bounded attempt counter, then dead-letter.

### Guarantees

| Property | Mechanism |
| --- | --- |
| No lost events | Outbox row survives a worker crash |
| No double effects | `inbox_events (consumer, event_id)` UNIQUE |
| No duplicate predictions | `UNIQUE (model_code, subject_type, subject_id)` |
| Bounded retries | `ai_worker_max_attempts` |
| Core unaffected | The worker is not on the money path |

### Explicitly not promised

**Exactly-once delivery.** The outbox is at-least-once; consumers are idempotent.
The guarantee is "one effect per subject", not "one execution". This is stated
rather than glossed.

## Consequences

**Positive**

* Transfer latency is unchanged by AI (measured: ~9 ms p50 for a balance read,
  unaffected by scoring).
* A model outage produces a backlog, not an outage.
* The AI workload is independently scalable and independently restartable.

**Negative**

* Alerts and scores lag by up to the poll interval (default 2 s).
* The worker is another process to operate.
* Event ordering is only approximately FIFO.

**Neutral**

* The core's own outbox relay and the AI worker both claim events; they are
  independent consumers, and both record their own inbox rows.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Synchronous scoring in the request | Adds latency and couples money movement to model availability |
| Separate message broker | More infrastructure for no isolation benefit; the outbox already provides the decoupling |
| Batch scoring on a schedule | Too much latency for alerting |
| Background thread inside the API process | No durability; lost on restart |

## Related

* [ADR-008 Transactional outbox](ADR-008-transactional-outbox.md)
* [ADR-020 Fallback strategy](ADR-020-ai-fallback-strategy.md)
