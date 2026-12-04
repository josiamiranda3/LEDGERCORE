# ARCHITECTURE

## Shape: a modular monolith

LEDGERCORE is a **single deployable unit with strict internal boundaries**. That
choice is deliberate (see [ADR-001](../adr/ADR-001-modular-monolith.md)):

* Financial invariants are enforced by *database transactions*. Splitting the
  ledger across services would turn a `COMMIT` into a distributed transaction,
  which means sagas, compensations and eventual consistency in the one place
  where strong consistency is non-negotiable.
* A small team can operate one process. Microservices multiply deployment,
  observability and failure-mode surface before the domain is even understood.
* Boundaries are still real: modules own their models, expose services, and
  communicate through explicit interfaces or domain events. Extracting a module
  later is a refactor, not a rewrite.

## Layering

```
┌──────────────────────────────────────────────────────────────┐
│ Presentation    FastAPI routers, Pydantic schemas,           │
│                 dependencies, error handlers                 │
├──────────────────────────────────────────────────────────────┤
│ Application     Services: use-case orchestration,            │
│                 transaction boundaries, authorization        │
├──────────────────────────────────────────────────────────────┤
│ Domain          SQLAlchemy models, enums, state machines,    │
│                 invariants, chart of accounts                │
├──────────────────────────────────────────────────────────────┤
│ Infrastructure  Engine/session factory, outbox, Redis,       │
│                 metrics, tracing, security primitives        │
└──────────────────────────────────────────────────────────────┘
```

Dependencies point inward. A router may call a service; a service may use domain
models and shared primitives; a domain model imports nothing from the API.

## Directory map

```
src/ledgercore/
├── main.py                 App factory: middleware, routers, lifespan
├── config.py               Validated settings (pydantic-settings)
├── bootstrap.py            Idempotent provisioning of reference data
├── cli.py                  seed / simulate / check
├── models_registry.py      Imports every model so metadata is complete
├── api/
│   ├── dependencies.py     Auth principal, tenant resolution, RBAC guards
│   ├── errors.py           One canonical error envelope
│   ├── schemas.py          Request/response models
│   └── routers/            One module per bounded context
├── shared/
│   ├── money/              Decimal arithmetic, currency exponents
│   ├── database/           Engine, sessions, guards, ORM base
│   ├── security/           Argon2id, JWT, webhook HMAC
│   ├── events/             Outbox/inbox models and relay
│   ├── exceptions/         Domain error hierarchy
│   └── observability/      Logging, metrics, tracing
├── modules/                Bounded contexts (see below)
└── workers/                Background loops and event handlers
```

## Bounded contexts

| Module | Owns | Does not own |
| --- | --- | --- |
| `identity` | Users, sessions, refresh tokens, roles, permissions | Organization membership policy |
| `organizations` | Tenants, memberships, org-level limits | Account lifecycle |
| `accounts` | Customer accounts, holders, products, status history | Ledger mechanics |
| `currencies` | Currency metadata, rates, quotes, conversions | Payment flows |
| `ledger` | Chart of accounts, journals, entries, balances projection | Business transaction state |
| `balances` | Available/reserved/blocked projections, history | The accounting truth (that's the ledger) |
| `transactions` | Transaction lifecycle, state machine | Ledger posting internals |
| `idempotency` | Key claiming, fingerprinting, stored responses | Business validation |
| `reversals` | Compensating transaction orchestration | Journal mirroring (delegated to the ledger) |
| `reservations` | Holds, TTL, confirmation, release | Balance arithmetic (delegated) |
| `limits` | Limit definitions and atomic consumption | Transaction validation |
| `fees` | Versioned fee rules, assessment, exemptions | Charging the customer (caller's job) |
| `payments` | Payment orders, attempts, refunds, webhooks, providers | Settlement accounting (delegated) |
| `reconciliation` | Ingestion, matching, classification, exceptions | Fixing discrepancies (manual) |
| `risk` | Rule evaluation, scoring, evidence, review | Blocking (the caller enforces) |
| `audit` | Append-only hash-chained trail | Deciding what is auditable |
| `analytics` | SQL aggregations, snapshots, series | Operational state |
| `administration` | Health, operations, integrity reports | Business logic |
| `intelligence` | Fraud scoring, explainability, behavioural analytics, forecasting, copilot, MLOps | Anything financial — it is read-only over the core (see [ADR-011](../adr/ADR-011-ai-separation.md)) |

## Request flow

A transfer request, end to end:

```
POST /api/v1/transfers
  │
  ├─ RequestContextMiddleware    bind request_id / correlation_id
  ├─ RateLimitMiddleware         Redis token bucket, local fallback
  ├─ MetricsMiddleware           route template + latency + status
  │
  ├─ dependencies.get_principal  decode JWT → user, org, role, permissions
  ├─ dependencies.require(...)   RBAC check: transaction:write
  ├─ dependencies.get_idempotency_key
  │
  ├─ router.create_transfer
  │    ├─ IdempotencyEngine.execute        claim key, fingerprint payload
  │    │    └─ TransactionService.create_transfer
  │    │         ├─ validate accounts (tenant, status, currency, limits)
  │    │         ├─ build Transaction (PENDING) + event
  │    │         ├─ transition → PROCESSING
  │    │         ├─ LedgerService.post_journal
  │    │         │    ├─ lock ledger accounts in id order
  │    │         │    ├─ validate balance (debits = credits)
  │    │         │    ├─ allocate gapless journal number
  │    │         │    ├─ insert journal + entries
  │    │         │    └─ apply balance deltas
  │    │         ├─ BalanceService.apply (both accounts)
  │    │         ├─ transition → COMPLETED
  │    │         └─ enqueue outbox event
  │    │    └─ store response under the idempotency key
  │    ├─ AuditService.record
  │    └─ session.commit()        ← one atomic unit
  │
  └─ response 201 with the transaction
```

The single `commit()` at the end is the point of the whole design: the journal,
both balance projections, the transaction state, its events, the idempotency
record and the audit entry are durable together or not at all.

## Transaction boundaries

Services **never commit**. They `flush()` so identifiers and constraints are
realised, and the caller (the router for HTTP, the worker for background work)
owns the commit. This makes it possible to compose operations — a capture that
also consumes a reservation and writes an audit entry — inside one transaction.

## Concurrency strategy

| Mechanism | Where | Purpose |
| --- | --- | --- |
| `SELECT … FOR UPDATE` on ledger accounts, ordered by id | `LedgerService._lock_accounts` | Deterministic lock order removes deadlock cycles |
| `SELECT … FOR UPDATE` on the balance row | `BalanceService.apply` | Serialises projection updates |
| `SELECT … FOR UPDATE SKIP LOCKED` | Outbox claim, reservation sweeper | Multiple workers, no double-processing |
| Conditional `UPDATE … WHERE status = 'ACTIVE'` | Reservation terminal transitions | The row count is the arbiter; value released once |
| `INSERT … ON CONFLICT DO UPDATE … RETURNING` | Journal numbers, limit usage | Gapless counters and atomic counters without read-modify-write |
| Unique constraints | Idempotency key, webhook event, transaction reference | Database is the final arbiter of duplicates |
| Retry on SQLSTATE `40001`/`40P01` | Error handler → client | Serialisation failures and deadlocks surface as `409` and are safely retryable |

## Event flow

```
business transaction ──┐
  journal             │
  balance projection  ├── COMMIT ──▶ outbox_events (PENDING)
  transaction state   │
  outbox event ───────┘
                                │
                     OutboxWorker (SKIP LOCKED)
                                │
                     handler(event, session)
                                │  inbox_events (consumer, event_id) UNIQUE
                                ▼
                        side effect + inbox row ── COMMIT

failure ──▶ attempts++ ──▶ exponential backoff ──▶ retry
        └─ attempts >= max ──▶ dead_letter_events (replayable)
```

Delivery is **at-least-once**. Consumers deduplicate through the inbox. No
exactly-once claim is made, because no end-to-end mechanism guarantees it here.

## Failure handling

| Failure | Behaviour |
| --- | --- |
| Constraint violation | Mapped to `409`/`422` with a stable code |
| Deadlock / serialisation failure | `409` with `deadlock_detected` / `serialization_failure`; safe to retry |
| Statement or lock timeout | `504` / `409`; no partial effect, transaction rolled back |
| Provider timeout | Payment stays `AUTHORIZING`; a webhook may still settle it |
| Provider unavailable | Payment `FAILED`, reservation released, `502` |
| Handler exception | Outbox retries with backoff, then dead-letters |
| Redis unavailable | Rate limiter degrades to per-process; never fails closed |
| Tracing unavailable | Startup continues; a warning is logged |

## Observability

* **Logs**: structlog JSON with `request_id`, `correlation_id`; secrets
  redacted recursively before they reach a sink.
* **Metrics**: Prometheus counters/histograms/gauges with bounded-cardinality
  labels only (route template, status, currency, event type) — never account
  numbers or amounts.
* **Traces**: OpenTelemetry, opt-in, FastAPI + SQLAlchemy instrumented.
* **Probes**: `/health` (liveness, no DB), `/ready` (DB + schema present).

## Scaling

The API is stateless apart from the shared database and Redis. Measured scaling
on the development machine (read endpoint):

| Workers | Peak RPS | p50 at 8 clients |
| --- | --- | --- |
| 1 | ~130 | 62 ms |
| 4 | ~347 | 26 ms |

Two operational requirements fall out of this, both learned by measurement
rather than assumption:

1. **Set `LEDGERCORE_SECRET_KEY` explicitly** when running more than one worker.
   Without it each process generates its own key and tokens issued by one worker
   are rejected by another. This is documented in
   [OPERATIONS](../operations/OPERATIONS.md).
2. The ledger's row locks serialize writes to the same accounts by design. Write
   throughput therefore scales with *account* cardinality, not worker count.

## What would change at higher scale

* Partition `journal_entries` by organization or time, keeping the hot partition
  small.
* Move analytical aggregation to read replicas or a warehouse.
* Replace the polling outbox relay with logical replication (`pg_logical`), which
  removes the polling latency and the claim contention.
* Extract `payments` (I/O-bound, provider-facing) into its own deployable, which
  is the one boundary where eventual consistency is acceptable.

These are documented as future work, not implemented, and are not claimed.
