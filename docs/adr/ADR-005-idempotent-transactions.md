# ADR-005 — Idempotent Transactions

**Status:** Accepted
**Date:** 2026-12-03
**Deciders:** Backend Lead, Financial Systems Engineer, Reliability Engineer

## Context

A client posts a transfer, the network drops before the response arrives, and the
client retries. Without protection, the customer is charged twice. This is one of
the most common real-world fintech incidents, and it happens on **successful**
operations — the worst kind to reverse.

Retries also arrive concurrently: mobile apps and gateways retry quickly, so two
requests with the same intent can be in flight simultaneously.

## Decision

Implement an **idempotency engine** over PostgreSQL.

### Protocol

| Situation | Behaviour |
| --- | --- |
| First use of a key | Claim it (`IN_PROGRESS`), execute, store the response, commit |
| Same key + same fingerprint | Replay the stored response; **no second effect** |
| Same key + different fingerprint | `409 idempotency_key_reused` |
| Concurrent duplicates | One executes; the other replays or gets `409 idempotency_request_in_progress` |
| Failure before commit | The `FAILED` record is committed; the key is reusable on retry |
| Failure after commit | The record and the effect are already committed; the retry replays |

### Mechanism

```sql
CREATE TABLE idempotency_records (...,
  scope VARCHAR(60) NOT NULL,
  key   VARCHAR(180) NOT NULL,
  request_fingerprint CHAR(64) NOT NULL,
  status VARCHAR(20) NOT NULL,          -- IN_PROGRESS | COMPLETED | FAILED
  response_status INT,
  response_body   JSONB,
  resource_id     UUID,
  expires_at      TIMESTAMPTZ NOT NULL,
  CONSTRAINT uq_idempotency_scope_key UNIQUE (scope, key)
);
```

The **unique constraint is the lock**. Claims use `SELECT … FOR UPDATE`; the
insert path uses a nested transaction so a lost race does not poison the outer
transaction.

The fingerprint is SHA-256 over a canonical JSON serialization (sorted keys), so
key order in a payload never causes a false conflict.

### Scopes

Keys are scoped per operation (`transfers`, `deposits`, `payments`,
`reversal:<tx_id>`, `refund:<payment_id>`). The same key on two different
operations is two different intents — correct, and covered by a test.

## Consequences

**Positive**

* Client retries are always safe, which removes the incentive to build unsafe
  retry logic.
* Duplicate detection does not depend on Redis availability.
* Stored responses make retries fast (no recomputation).
* Fingerprinting catches the dangerous case — reusing a key with a *different*
  amount — instead of silently replaying the wrong result.

**Negative**

* Every money-moving write pays for one extra row read and write.
* Keys must expire (24 h default) or the table grows without bound. A worker
  purges them.
* A client that never sends a key gets no protection; idempotency is opt-in at
  the protocol level, as it is everywhere.

**Neutral**

* The stored response is a JSON snapshot. If the response schema changes, an old
  replay may be missing new fields; acceptable for a 24 h window.

## Why not Redis

Redis `SET NX` is the common shortcut. It fails the requirement:

* A restart can lose the key, allowing a duplicate **money movement**.
* It offers no stored response, so the retry cannot return the original result.
* It has no transaction with the financial write, so "effect committed but key
  lost" is possible.

Redis is fine for rate limiting; it is not acceptable as the duplicate-prevention
authority for money.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Redis `SETNX` | Not durable; no stored response; cannot commit atomically with the effect |
| Natural-key uniqueness only (e.g. a request hash column) | Works for simple cases, but cannot store and replay the response, and cannot distinguish "in progress" from "done" |
| Client-generated transaction IDs with upsert | Closer, but still lacks response replay and conflict detection semantics |
| Database advisory locks | Session-scoped; releases on disconnect; unsuitable for cross-request protection |

## Compliance

* `src/ledgercore/modules/idempotency/` — model, engine, fingerprinting.
* `docs/api/API_REFERENCE.md#idempotency` — the contract.
* Tests: `tests/integration/test_risk_audit_idempotency.py` (engine semantics)
  and `tests/concurrency/test_concurrency.py::TestConcurrentIdempotency`
  (concurrent duplicates produce at most one transaction).
* End-to-end verified in `scripts/e2e_walkthrough.py`.
