# DOMAIN_MODEL

## Aggregate map

```
Organization (tenant boundary)
 ├── Membership ──────────────▶ User
 ├── AccountProduct
 ├── Account ─┬── AccountHolder
 │            ├── CustomerBalance (projection)
 │            └── LedgerAccount ──┐
 ├── Transaction ── TransactionEvent
 ├── Journal ── JournalEntry ◀────┘
 ├── Reservation ── ReservationEvent
 ├── PaymentOrder ─┬── PaymentAttempt
 │                 └── Refund
 ├── ExchangeQuote
 ├── FeeRule ── FeeRuleVersion ── FeeAssessment
 ├── TransactionLimit ── LimitUsage
 ├── RiskRule ── RiskAssessment ── RiskEvent
 ├── ReconciliationRun ── ReconciliationItem
 └── AuditLog (hash-chained)
```

Every financial row carries `organization_id`. Tenant isolation is enforced by
always filtering on the organization taken **from the access token**, never from
the request payload.

## Core entities

### Organization
A tenant. Holds the functional currency for consolidated reporting (default
`BRL`), a country code, a status, and provisioning settings. Closing an
organization is a one-way transition.

**Invariant**: a closed organization cannot receive new members or change status.

### User
A principal with an Argon2id password hash, status, failed-login counter and
optional external OIDC identity (`external_subject` + `external_issuer`).

**Invariants**: password hashes never store plaintext; failed attempts are
counted and lead to a timed lockout; deactivated users cannot authenticate.

### Membership
Links a user to an organization with a role (`OWNER`, `ADMIN`, `OPERATOR`,
`ANALYST`, `AUDITOR`, `VIEWER`). Unique per `(organization_id, user_id)`.

**Invariant**: the last active `OWNER` of an organization cannot be removed.

### Account
A customer-facing account denominated in exactly one currency, backed by exactly
one `LedgerAccount`.

| Field group | Meaning |
| --- | --- |
| Identity | `account_number` (unique, human-facing), `display_name`, `account_type` |
| Status | `ACTIVE`, `SUSPENDED`, `BLOCKED`, `CLOSED` + severity reason |
| Currency | `currency` (denomination), `functional_currency` (reporting) |
| Limits | `overdraft_limit`, `per_transaction_limit`, `daily_limit`, `monthly_limit` |
| Provenance | `opened_at`, `closed_at`, `version` |

**Invariants**:
* `CLOSED` is terminal and requires a zero ledger balance and no active holds.
* A `BLOCKED` account cannot be debited.
* Only `ACTIVE` accounts can send or hold; `ACTIVE` and `SUSPENDED` can receive.

Account status changes append to `account_status_history` — never overwrite.

### LedgerAccount
A node in the chart of accounts. Carries `account_class`
(ASSET/LIABILITY/EQUITY/REVENUE/EXPENSE), a derived `nature`
(DEBIT/CREDIT), a currency, `is_postable`, `allows_negative` and an optional
`overdraft_limit`.

**Invariants**:
* Only `POSTED`-eligible (`is_postable=True`, status `ACTIVE`) accounts receive
  entries.
* Parent roll-up accounts are never postable.
* A posting that would drive the natural balance below its floor is rejected
  unless the account explicitly allows it.

### Journal / JournalEntry
A journal is one accounting operation; entries are its individual lines.

**Invariants** (enforced by the database, see
[DATABASE_SCHEMA](../database/DATABASE_SCHEMA.md)):
* `sum(debits) = sum(credits)` in the transaction currency.
* `sum(functional debits) = sum(functional credits)`.
* At least two entries, each strictly positive.
* All entries of one journal share one currency.
* A posted journal is immutable except for its reversal link.

### Transaction
The business-level record of a money movement, linked 1:1 to its journal.

**State machine**:
```
PENDING ──▶ PROCESSING ──▶ COMPLETED ──▶ PARTIALLY_REVERSED ──▶ REVERSED
   │             │
   ├──▶ FAILED   └──▶ FAILED
   └──▶ CANCELLED
```
Terminal states (`FAILED`, `CANCELLED`, `REVERSED`) have no outgoing
transitions. `COMPLETED` can only move to a reversal state — never back.

### CustomerBalance
The operational projection answering "how much can this customer spend now".

```
available = ledger − reserved − blocked
```

**Invariants**: none of the components go negative; `available` equals that
expression (a database CHECK enforces the identity so the projection cannot
drift silently).

### Reservation
A hold on available balance with a TTL and a four-state terminal lifecycle.

```
ACTIVE ──▶ CONFIRMED
   ├─────▶ RELEASED
   ├─────▶ EXPIRED
   └─────▶ CANCELLED
```

**Invariant**: a hold's value is released exactly once. Terminal transitions use
a conditional `UPDATE … WHERE status='ACTIVE'`; the winning row count decides.

### PaymentOrder
A payment intent, separate from the transaction, with its own machine:

```
CREATED → AUTHORIZING → AUTHORIZED → CAPTURING → CAPTURED → SETTLING → SETTLED
    │           │            │                                  │
    └─ CANCELLED└─ REJECTED  └─ CANCELLED/EXPIRED                └─ PARTIALLY_REFUNDED → REFUNDED
```

**Invariant**: `refunded_amount ≤ amount`; a refund can never exceed what was
captured.

### ExchangeQuote
A priced conversion with a frozen rate, spread, fee and rounding, valid until
`expires_at`.

**Invariant**: a quote is consumed at most once (`ACTIVE → CONSUMED`).

### FeeRule / FeeRuleVersion
The rule is stable identity; the version is immutable pricing parameters.
Assessments reference the version used, so repricing never rewrites history.

**Invariant**: `percentage_rate ∈ [0, 1]`; assessed fees are never negative.

### RiskAssessment
The explainable output of one evaluation: score (0–100), level
(LOW/MEDIUM/HIGH/CRITICAL), decision (ALLOW/REVIEW/BLOCK), the rules that fired
and the evidence behind them.

**Invariant**: a score is always accompanied by stored evidence; no decision is
unexplainable.

### AuditLog
Append-only, hash-chained. `entry_hash` covers the record content plus
`previous_hash`, so modifying or deleting any row breaks verification for every
later row.

**Invariant**: no `UPDATE`, no `DELETE` — enforced by a database trigger.

## Value objects

| Object | Rules |
| --- | --- |
| `Money` | `Decimal` amount + currency; rejects floats, non-finite values and excess precision; cross-currency arithmetic raises |
| `Currency` | ISO-4217 code, exponent is the scale authority |
| `AccountClass` / `AccountNature` | Determines the meaning of a debit or credit |
| `ReservationStatus` / `TransactionStatus` | Terminal states have no outgoing transitions |

## Cross-cutting invariants

1. **Tenant isolation** — every query filters on the tokens's organization.
2. **Monetary exactness** — no floats anywhere in the money path.
3. **Append-only financial history** — postings and audit entries are immutable.
4. **Balanced books** — debits equal credits, always, twice over.
5. **Single effect per idempotency key** — enforced by a unique constraint.
6. **Time** — every persisted instant is timezone-aware UTC; naive datetimes are
   rejected at the type boundary.

## Related

* [ACCOUNTING_MODEL](ACCOUNTING_MODEL.md) — the ledger rules in depth
* [MULTI_CURRENCY](MULTI_CURRENCY.md) — conversion mechanics
* [DATABASE_SCHEMA](../database/DATABASE_SCHEMA.md) — how invariants are enforced
