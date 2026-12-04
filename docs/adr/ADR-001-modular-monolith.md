# ADR-001 — Modular Monolith

**Status:** Accepted
**Date:** 2026-12-03
**Deciders:** Principal Architect, Backend Lead, Reliability Engineer

## Context

LEDGERCORE spans twenty distinct domains: identity, tenancy, accounts,
currencies, ledger, transactions, balances, idempotency, reversals,
reservations, limits, fees, payments, reconciliation, risk, audit, analytics,
administration, background processing and observability.

The financial core imposes a hard requirement: **a transfer must move money and
record its journal atomically**. Splitting that across process boundaries would
turn a single `COMMIT` into a distributed transaction.

## Decision

Build a **modular monolith**: one deployable unit, one database, strict internal
module boundaries.

* Each bounded context lives in `src/ledgercore/modules/<name>/` and owns its
  models, service layer and router.
* Modules communicate through **explicit service calls** or **domain events**,
  never by touching each other's tables.
* One process-wide `Base`/`MetaData` makes the schema migratable in one
  migration, while modules stay logically independent.
* Shared cross-cutting code lives in `shared/` and never imports a domain module.

## Consequences

**Positive**

* Financial invariants are enforced by a single database transaction. No sagas,
  no compensating orchestration, no eventual consistency in the money path.
* One deployment, one log stream, one trace — operable by a small team.
* Refactoring boundaries is cheap while the domain is still evolving.
* Integration tests can exercise a complete cross-domain flow in-process.

**Negative**

* Modules can accidentally couple: nothing at runtime prevents an import that
  should not exist. Reviewed by convention and by keeping `shared/` dependency-free.
* A single process is a single blast radius.
* Independent scaling requires care (the API scales horizontally; workloads do
  not isolate automatically).

**Neutral**

* Extracting a module later (payments is the likeliest candidate, being
  I/O-bound and provider-facing) is a refactor, not a rewrite — which is exactly
  the property a monolith should preserve.

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| Microservices per domain | Distributed transactions on the money path; operational overhead before the domain is understood |
| Single-tier layered app (no module boundaries) | Becomes unmaintainable at this breadth; invites cross-domain table access |
| Event-sourced core | Strong fit conceptually, but adds projection/rebuild complexity that would obscure the ledger guarantees this project is meant to demonstrate |
| Modular monolith with a message broker | The outbox already provides decoupling without a broker dependency; a broker can be added behind the same interface later |

## Compliance

* `docs/architecture/ARCHITECTURE.md` documents boundaries and dependency
  direction.
* `models_registry.py` is the single place that imports every model, keeping the
  schema complete without coupling modules at import time.
* Services never commit; the caller owns transaction boundaries
  (see [ADR-003](ADR-003-postgresql-source-of-truth.md)).
