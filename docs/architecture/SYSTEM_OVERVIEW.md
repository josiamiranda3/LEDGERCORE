# SYSTEM_OVERVIEW

## What LEDGERCORE is

LEDGERCORE is a **financial transaction engine and core banking simulation**. It
implements the accounting and operational machinery a fintech needs to move
value between accounts safely: customer accounts, a double-entry ledger,
multi-currency conversion, payment orchestration, balances with holds, limits,
fees, reconciliation, risk scoring and a tamper-evident audit trail.

It is a **backend-only** system. There is no UI beyond the generated OpenAPI
documentation.

## What LEDGERCORE is not

| Not this | Why it matters |
| --- | --- |
| A real payment processor | No PSP, acquirer or bank connection exists. Providers are local simulations. |
| A regulated financial institution | No licence, no certification, no compliance programme. |
| A real-money system | Nothing here may be used to move actual funds. |
| A production-ready bank core | It is designed with production *discipline* (immutability, idempotency, concurrency control) but has not been through the operational hardening, capacity planning, DR rehearsals or regulatory audits a real deployment requires. |

## Product definition

| Attribute | Value |
| --- | --- |
| Name | LEDGERCORE |
| Category | Financial Transaction Engine / Core Banking Simulation |
| Business model | Hybrid (platform + per-transaction pricing mechanics) |
| Currencies | Multi-currency, currency-exponent aware |
| Accounting model | Double-entry bookkeeping |
| Authentication | JWT (native) and OAuth2/OIDC (external IdP) |
| Architecture | Modular monolith |
| Scope | Complete backend |
| AI | Optional, additive-only anomaly signal |

## Capability map

### Money movement
Internal transfers, simulated deposits and withdrawals, scheduled transfers,
order execution, payments with authorize → capture → settle, full and partial
refunds, and compensating reversals.

### Accounting
A chart of accounts provisioned per tenant, journals with balanced entries,
immutable postings, reversal journals, per-account statements with running
balances, financial-period reporting and an integrity auditor.

### Multi-currency
Currency metadata with ISO-4217 exponents, an append-only exchange-rate
history, time-boxed quotes with a frozen applied rate, two-leg FX conversion with
position accounts, spread and fee handling, and functional-currency (BRL)
reporting values attached to every entry.

### Operational state
Balance projections (ledger / available / reserved / blocked / pending),
financial reservations with TTL and single-release semantics, transaction limits
(per-transaction, daily, monthly, total) consumed atomically, and versioned fee
rules with exemptions.

### Trust and control
Idempotency engine, RBAC with tenant-scoped roles, organisation isolation,
risk scoring with explainable evidence, a hash-chained audit log, webhook
signature verification and replay-window enforcement.

### Platform
Transactional outbox with at-least-once delivery and dead-letter handling,
idempotent consumers, structured logging with correlation IDs, Prometheus
metrics, OpenTelemetry tracing, health/readiness probes and analytical
reporting.

## Financial Intelligence layer

An optional, isolated analysis layer sits beside the core. It never writes to
financial tables and is disabled by default.

| Capability | Nature |
| --- | --- |
| Fraud scoring (rules + ML) | Advisory; a deterministic policy decides alerting |
| Explainability (SHAP) | Attribution of model output, explicitly not causal |
| Intelligent reconciliation | Suggests pairings; a human decides |
| Behavioural analytics | Operational patterns only, no personal inference |
| Forecasting | Operational flow, never account balances |
| Copilot | Read-only, eight typed tools, no financial capability |
| MLOps | Registry, lifecycle gates, drift detection |

The architecture, guarantees and limits are documented in
[`docs/ai/AI_OVERVIEW.md`](../ai/AI_OVERVIEW.md). The core remains fully functional
with this layer disabled, broken or absent — that property is tested, not assumed.

## The ten moment-to-moment guarantees

1. Every posted journal satisfies `sum(debits) = sum(credits)` in the
   transaction currency **and** in the functional currency.
2. Posted journals and entries cannot be updated or deleted — by the
   application *or* by direct SQL.
3. Every audit record is hash-chained to its predecessor; tampering is
   detectable.
4. A monetary amount is never represented as a binary float.
5. Amounts in different currencies are never summed.
6. A repeated `Idempotency-Key` with the same payload produces one effect; with
   a different payload it produces a `409`.
7. Two concurrent debits cannot overdraw an account.
8. A reservation's held value is released exactly once, even if release,
   expiry and confirmation race.
9. A transaction in a terminal state can never silently return to an earlier
   state.
10. Every financial mutation and its domain event commit in the same database
    transaction.

## Intended use

* A reference implementation for engineers learning how financial cores are
  built.
* A portfolio artefact demonstrating architecture, testing and operational
  thinking.
* A harness for experimenting with ledger designs, reconciliation strategies or
  risk rules.

## Environment expectations

* Python 3.12, PostgreSQL 16, Redis 7 (or 5+, with a documented caveat).
* Single-node deployment is the design centre. Horizontal scaling of the API is
  supported (stateless processes) and was measured; see
  [OPERATIONS](operations/OPERATIONS.md).

## Related reading

* [ARCHITECTURE](architecture/ARCHITECTURE.md) — how the modules fit together
* [DOMAIN_MODEL](../domain/DOMAIN_MODEL.md) — the entities and their invariants
* [ACCOUNTING_MODEL](../domain/ACCOUNTING_MODEL.md) — the ledger rules in detail
* [SECURITY](../security/SECURITY.md) — the threat model and controls
