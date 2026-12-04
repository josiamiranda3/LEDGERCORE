# API_REFERENCE

Base URL: `http://localhost:8000/api/v1`
Interactive documentation: `GET /docs` (OpenAPI 3.1 at `/openapi.json`)

77 endpoints. All monetary values are serialized as **decimal strings**
(`"1234.56"`), never JSON numbers.

## Conventions

### Authentication

Every endpoint except `/auth/register`, `/auth/login`, `/auth/refresh`,
`/webhooks/{provider}`, `/health`, `/ready` and `/metrics` requires:

```
Authorization: Bearer <access_token>
```

The access token carries the **active organization**. Tenant-scoped endpoints
return `403 organization_context_required` when the token has no organization.

### Error envelope

Every failure returns the same shape:

```json
{
  "error": {
    "code": "insufficient_available_balance",
    "message": "operation would overdraw the available balance",
    "details": { "account_id": "...", "available_balance": "800.00" }
  },
  "request_id": "6f4a932d-a4b6-45dd-9d93-92bf61ca12f1"
}
```

| HTTP | Codes |
| --- | --- |
| 400 | `domain_error` |
| 401 | `missing_bearer_token`, `token_invalid`, `token_expired`, `token_revoked`, `invalid_credentials`, `account_locked` |
| 403 | `authorization_failed`, `permission_denied`, `organization_context_required` |
| 404 | `not_found` |
| 409 | `conflict`, `unique_violation`, `idempotency_key_reused`, `invalid_state_transition`, `deadlock_detected`, `serialization_failure`, `reservation_not_releasable`, `payment_not_capturable` |
| 422 | `validation_error`, `insufficient_funds`, `limit_exceeded`, `journal_unbalanced`, `currency_mismatch`, `webhook_signature_invalid`, `request_validation_error` |
| 429 | `rate_limited` |
| 502 | `provider_error` |
| 503 | `database_unavailable` |
| 504 | `statement_timeout` |

`401`/`409`/`422` from PostgreSQL deadlocks and serialization failures are safe
to retry with the same `Idempotency-Key`.

### Pagination

```
GET /accounts?page=2&page_size=25
```

```json
{
  "items": [ ... ],
  "meta": { "total": 132, "page": 2, "page_size": 25, "pages": 6, "has_next": true }
}
```

`page_size` is capped at 200 (`422` above that).

### Idempotency

Send `Idempotency-Key: <string>` on any money-moving `POST`. Semantics:

| Situation | Result |
| --- | --- |
| First use | Operation executes; response stored |
| Same key, same payload | Stored response replayed; **no second effect** |
| Same key, different payload | `409 idempotency_key_reused` |
| Concurrent duplicates | One executes; the other gets the stored result or `409 idempotency_request_in_progress` |
| Failure before commit | Key released for retry |
| Failure after commit | Stored result replayed |

Keys are scoped per operation, expire after 24 h
(`LEDGERCORE_IDEMPOTENCY_TTL_HOURS`), and are limited to 180 characters.

---

## Authentication

### `POST /auth/register`
Creates a user and returns a token pair.

```json
{ "email": "alice@example.com", "password": "Str0ngPassw0rd!", "full_name": "Alice" }
```
→ `201` `{ access_token, refresh_token, token_type: "Bearer", expires_in, refresh_expires_in }`

Password policy: ≥ 10 chars, mixed case, at least one digit.

### `POST /auth/login`
```json
{ "email": "alice@example.com", "password": "Str0ngPassw0rd!", "organization_id": "uuid|null" }
```
→ `200` token pair. Supplying `organization_id` binds the token to a tenant and
grants that tenant's role and scopes.

### `POST /auth/refresh`
```json
{ "refresh_token": "..." }
```
→ `200` new pair. Rotates the token; replaying an already-rotated token revokes
the whole session family.

### `POST /auth/logout`
```json
{ "refresh_token": "..." }
```
→ `200 { "message": "session revoked" }`

### `POST /auth/oidc`
```json
{ "id_token": "...", "organization_id": "uuid|null" }
```
Validates an external OIDC ID token (issuer, audience, signature, expiry) and
links or provisions the local user. Requires `LEDGERCORE_OIDC_ENABLED=true`.

### `GET /auth/me`
→ `200` `{ user, organization_id, role, permissions[] }`

---

## Organizations

### `POST /organizations`
```json
{
  "slug": "acme-fintech",
  "legal_name": "Acme Fintech Ltda.",
  "trade_name": "Acme",
  "organization_type": "FINTECH",
  "country_code": "BR",
  "functional_currency": "BRL"
}
```
→ `201` organization. Provisions the chart of accounts, default products, fee
rules, limits and risk rules in the same transaction.

`organization_type`: `FINTECH` | `MERCHANT` | `MARKETPLACE` | `BANK` | `INTERNAL`

### `GET /organizations/current`, `GET /organizations/mine`
Current tenant / all tenants the caller belongs to.

### `GET /organizations/members`, `POST /organizations/members`
List or add members. Roles: `OWNER`, `ADMIN`, `OPERATOR`, `ANALYST`, `AUDITOR`,
`VIEWER`.

### `DELETE /organizations/members/{user_id}`
→ `204`. The last owner cannot be removed (`409 last_owner`).

---

## Accounts

### `POST /accounts`
```json
{
  "display_name": "Alice Checking",
  "account_type": "CHECKING",
  "currency": "BRL",
  "product_code": "CHECKING_STD",
  "holder_name": "Alice",
  "holder_type": "INDIVIDUAL",
  "allows_overdraft": false,
  "overdraft_limit": "0.00",
  "per_transaction_limit": "50000.00",
  "daily_limit": "200000.00"
}
```
→ `201` account with `ledger_account_id` linked.

`account_type`: `CHECKING` | `SAVINGS` | `WALLET` | `MERCHANT` | `INTERNAL` |
`CLEARING`

### `GET /accounts`
Filters: `status`, `account_type`, `currency`, `holder_user_id`; paginated.

### `GET /accounts/{id}`
→ `200` account.

### `GET /accounts/{id}/balance`
```json
{
  "account_id": "...", "currency": "BRL",
  "ledger_balance": "10000.000000000000",
  "available_balance": "9800.000000000000",
  "reserved_amount": "200.000000000000",
  "blocked_amount": "0.000000000000",
  "pending_amount": "0.000000000000",
  "as_of": "2026-12-04T07:00:00Z"
}
```

### `GET /accounts/{id}/statement`
Query: `page`, `page_size`, `date_from`, `date_to`.
→ opening/closing balances, totals and lines with a running balance.

### `POST /accounts/{id}/status`
```json
{ "status": "BLOCKED", "reason": "fraud investigation" }
```
→ `200`. Closing requires a zero balance and no active holds.

### `GET /accounts/{id}/verify-balance`
→ `{ consistent, projection, ledger_derived, drift }`

---

## Transactions

### `POST /transfers`
```json
{
  "source_account_id": "...",
  "destination_account_id": "...",
  "amount": "1234.56",
  "currency": "BRL",
  "description": "Invoice 42",
  "scheduled_for": null
}
```
→ `201` transaction (`COMPLETED`), or `PENDING` when `scheduled_for` is in the
future.

Rejections: `422 insufficiency`, `403`, `422 cross_currency_transfer_requires_fx`,
`409` on idempotency conflict.

### `POST /deposits` / `POST /withdrawals`
Simulated funding and cash-out.

```json
{ "account_id": "...", "amount": "500.00", "currency": "BRL", "description": "..." }
```

### `GET /transactions`
Filters: `account_id`, `status`, `transaction_type`, `currency`, `date_from`,
`date_to`.

### `GET /transactions/{id}`
Includes the ordered lifecycle `events[]`.

### `POST /transactions/{id}/reversals`
```json
{ "amount": "300.00", "reason": "customer request" }
```
Omit `amount` for a full reversal. → `201`

```json
{
  "original_transaction_id": "...",
  "reversal_transaction_id": "...",
  "original_status": "PARTIALLY_REVERSED",
  "reversed_amount": "300.00",
  "is_full": false,
  "journal_id": "..."
}
```

### `GET /transactions/{id}/reversals`
All reversals of a transaction.

---

## Ledger

### `GET /ledger/accounts`
Chart of accounts. Filters: `account_class`, `currency`, `postable_only`.

### `GET /ledger/journals`, `GET /ledger/journals/{id}`
Journal list / detail with entries.

### `GET /ledger/entries`
Filters: `ledger_account_id`, `journal_id`, `direction`.

### `GET /ledger/integrity`
```json
{
  "journals_unbalanced": 0,
  "journals_unbalanced_functional": 0,
  "journals_missing_sides": 0,
  "invalid_balance_rows": 0,
  "ok": true
}
```

---

## Payments

### `POST /payments`
```json
{
  "source_account_id": "...",
  "amount": "300.00",
  "currency": "BRL",
  "provider_code": "simulated_fast",
  "description": "Order 1234",
  "external_reference": "PSP-999",
  "auto_authorize": true,
  "metadata": { "simulate": "DECLINED" }
}
```
→ `201` payment. Status is `AUTHORIZED`, `REJECTED`, `FAILED`, `CANCELLED`, or
stays `AUTHORIZING` on timeout/pending.

Deterministic test hooks via `metadata.simulate`:
`DECLINED` | `TIMEOUT` | `PENDING` | `UNAVAILABLE`.

Providers: `simulated_fast` (synchronous), `simulated_slow` (asynchronous,
settles on webhook).

### `POST /payments/{id}/capture`
```json
{ "amount": "300.00" }
```
→ `200` `CAPTURED`, posts the capture journal and consumes the hold.

### `POST /payments/{id}/settle`
```json
{ "provider_fee": "5.00" }
```
→ `200` `SETTLED`.

### `POST /payments/{id}/cancel`
```json
{ "reason": "customer cancelled" }
```

### `POST /payments/{id}/refunds`
```json
{ "amount": "100.00", "reason": "damaged item" }
```
Omit `amount` to refund the remainder. → `201`

### `GET /payments/{id}`, `GET /payments`, `GET /payments/{id}/refunds`
Reads. `GET /payments/providers/available` lists provider capabilities.

### `POST /webhooks/{provider_code}`
Raw body + `X-Webhook-Signature: t=<ts>,v1=<hex>`.

```json
{ "event_id": "evt_1", "event_type": "payment.settled", "data": { "payment_reference": "PAY-..." } }
```
→ `200 { processed, duplicate }`. Invalid signature → `422 webhook_signature_invalid`.
Duplicates are acknowledged, not re-applied.

---

## Currencies & FX

### `GET /currencies`
Code, exponent, symbol, flags.

### `GET /currencies/rates?base=USD&quote=BRL&limit=100`
Append-only rate history.

### `POST /exchange/quotes`
```json
{
  "source_currency": "BRL",
  "target_currency": "USD",
  "source_amount": "1000.00",
  "ttl_seconds": 120,
  "spread_bps": 50,
  "fee_rate": "0.01"
}
```
→ `201` `{ quote_id, applied_rate, target_amount, fee_amount, expires_at, status }`

### `GET /exchange/quotes/{quote_id}`
Quote detail including its current status.

### `POST /exchange/conversions`
```json
{ "quote_id": "...", "source_account_id": "...", "target_account_id": "..." }
```
→ `201` with `journal_ids[]` (two or three leg journals).

---

## Reservations & limits

### `POST /reservations`
```json
{
  "account_id": "...",
  "amount": "200.00",
  "currency": "BRL",
  "ttl_seconds": 900,
  "purpose": "card authorization",
  "reference_type": "payment",
  "reference_id": "..."
}
```
→ `201`. Reduces `available_balance` immediately; no ledger movement.

### `POST /reservations/{id}/confirm`, `/release`
Confirm consumes the hold (the caller posts the journal). Release returns it.
Repeating either → `409`.

### `POST /limits` / `GET /limits` / `GET /limits/usage`
```json
{
  "scope": "ACCOUNT",
  "scope_id": "...",
  "currency": "BRL",
  "window": "DAILY",
  "max_amount": "100000.00",
  "max_count": 50,
  "transaction_type": "INTERNAL_TRANSFER"
}
```
`window`: `PER_TRANSACTION` | `DAILY` | `MONTHLY` | `TOTAL`

---

## Fees

### `POST /fees/rules`
```json
{
  "code": "TRANSFER_STD",
  "name": "Standard transfer",
  "currency": "BRL",
  "calculation_type": "PERCENTAGE",
  "percentage_rate": "0.005",
  "minimum_fee": "0.50",
  "maximum_fee": "25.00",
  "transaction_type": "INTERNAL_TRANSFER"
}
```
`calculation_type`: `FIXED` | `PERCENTAGE` | `TIERED` | `MIXED`.

### `POST /fees/rules/{id}/versions`
Publishes an immutable new version; existing assessments keep their old version.

### `GET /fees/rules`, `GET /fees/assessments`
Current rules / frozen applied fees with the rule version used.

---

## Reconciliation

### `POST /reconciliation/runs`
```json
{
  "source_type": "PAYMENT_PROVIDER",
  "period_start": "2026-12-01T00:00:00Z",
  "period_end": "2026-12-02T00:00:00Z",
  "provider_code": "simulated_fast",
  "time_tolerance_seconds": 300,
  "amount_tolerance": "0.00",
  "records": [
    { "external_reference": "PSP-1", "amount": "100.00", "currency": "BRL", "occurred_at": "2026-12-01T10:00:00Z" }
  ]
}
```
→ `201` run with counters and a summary.

### `GET /reconciliation/runs`, `GET /reconciliation/runs/{id}`, `GET /reconciliation/runs/{id}/items`
Reads; items carry `MATCHED` / `MISMATCHED` / `MISSING_INTERNAL` /
`MISSING_EXTERNAL` / `DUPLICATE` / `UNDER_REVIEW`.

### `POST /reconciliation/items/{id}/resolve`
```json
{ "resolution": "RESOLVED", "note": "verified against provider portal" }
```

### `POST /reconciliation/ingest/csv`
Raw CSV plus `period_start`, `period_end`; requires
`external_reference, amount, currency, occurred_at` columns.

---

## Risk

### `GET /risk/assessments`
Filters: `level`, `decision`, `review_status`.

### `GET /risk/assessments/{id}`, `GET /risk/assessments/{id}/events`
Assessment with score, level, decision, evidence and the rules that fired.

### `POST /risk/assessments/{id}/review`
```json
{ "approved": true, "note": "verified with the customer" }
```

### `GET /risk/rules`
Active rule catalogue with thresholds.

---

## Reports

### `GET /reports/transactions?currency=BRL&date_from=...&date_to=...`
Totals, volumes, averages, deposits, withdrawals, reversal and success rates,
breakdown by type.

### `GET /reports/balances?currency=BRL`
Consolidated ledger/available/reserved/blocked plus a per-account-type split.

### `GET /reports/fees?currency=BRL`
Fee revenue and waivers, broken down by rule and version.

### `GET /reports/operations`
Pending payments, reconciliation exceptions, FX volumes.

### `GET /reports/daily-series?currency=BRL&days=30`
Gap-filled daily volume series for charting.

---

## Audit

### `GET /audit/logs`
Filters: `action`, `resource_type`, `resource_id`, `actor_id`, `date_from`,
`date_to`.

### `GET /audit/verify`
```json
{ "valid": true, "checked": 5000, "problems": [] }
```
A `false` result means a record was modified or removed.

---

## Administration

| Endpoint | Auth | Purpose |
| --- | --- | --- |
| `GET /admin/health` | none | Liveness + dependency status |
| `GET /admin/ready` | none | Readiness (DB + schema) |
| `GET /admin/metrics` | none | Prometheus exposition |
| `GET /admin/operations` | bearer | Outbox backlog, workers, sweeper, exceptions |
| `GET /admin/integrity/ledger` | bearer | Accounting equation audit |
| `GET /admin/integrity/balances` | bearer | Projection vs ledger drift |
| `GET /admin/counts` | bearer | Row counts |

Un-prefixed aliases exist at `/health`, `/ready` and `/metrics` for probe
compatibility.

---

---

## Financial Intelligence (AI)

30 endpoints under `/api/v1/ai`. **All are read-only over the financial core** —
none can create, modify, approve or reverse a financial fact. They are disabled
by default and return `422 ai_disabled` until `LEDGERCORE_AI_ENABLED=true`.

### Fraud

| Endpoint | Permission | Purpose |
| --- | --- | --- |
| `POST /ai/fraud/score` | `risk:read` | Score a transaction (rules + optional ML) |
| `GET /ai/fraud/alerts` | `risk:read` | List alerts (filter `status`, `severity`) |
| `GET /ai/fraud/alerts/{id}` | `risk:read` | One alert |
| `POST /ai/fraud/alerts/{id}/review` | `risk:review` | Record a human decision |
| `GET /ai/fraud/transactions/{id}/explanation` | `risk:read` | SHAP explanation |
| `GET /ai/fraud/predictions` | `risk:read` | Prediction history |

```json
POST /api/v1/ai/fraud/score
{ "transaction_id": "uuid", "explain": true, "create_alert": true }
```
→ `200`
```json
{
  "score": 62,
  "risk_category": "HIGH",
  "anomaly_score": 0.081,
  "is_anomaly": true,
  "rules": [{ "code": "STRUCTURING_PATTERN", "weight": 32, "severity": "CRITICAL", "evidence": {...} }],
  "explanation": { "method": "SHAP", "top_features": [...], "caveats": "..." },
  "evaluation_status": "COMPLETED",
  "disclaimer": "Advisory output only. The risk score is not a fraud probability..."
}
```

### Reconciliation

| Endpoint | Permission |
| --- | --- |
| `POST /ai/reconciliation/suggest` | `reconciliation:write` |
| `GET /ai/reconciliation/candidates` | `reconciliation:read` |
| `GET /ai/reconciliation/candidates/{id}` | `reconciliation:read` |
| `POST /ai/reconciliation/candidates/{id}/review` | `reconciliation:write` |

Suggestions never apply themselves; currency mismatch blocks a pair and ambiguous
candidates are flagged.

### Behaviour, forecasting, copilot, models

| Endpoint | Permission |
| --- | --- |
| `GET /ai/behavior/accounts/{id}` | `account:read` |
| `GET /ai/behavior/accounts/{id}/anomalies` | `account:read` |
| `GET /ai/behavior/indicators` | `account:read` |
| `POST /ai/forecast` | `report:read` |
| `GET /ai/forecast` | `report:read` |
| `GET /ai/forecast/{id}` | `report:read` |
| `GET /ai/forecast-accuracy` | `report:read` |
| `POST /ai/copilot/conversations` | `report:read` |
| `POST /ai/copilot/conversations/{id}/messages` | `report:read` |
| `GET /ai/copilot/conversations` | `report:read` |
| `GET /ai/copilot/conversations/{id}` | `report:read` |
| `GET /ai/copilot/tools` | `report:read` |
| `GET /ai/copilot/tool-executions` | `audit:read` |
| `GET /ai/models` | `risk:read` |
| `GET /ai/models/{id}` | `risk:read` |
| `GET /ai/models/{id}/versions` | `risk:read` |
| `GET /ai/models/{id}/metrics` | `risk:read` |
| `POST /ai/models/{id}/evaluate` | `admin:manage` |
| `POST /ai/models/train` | `admin:manage` |
| `GET /ai/model-drift` | `risk:read` |
| `GET /ai/health` | `report:read` |
| `GET /ai/metrics` | authenticated |

Full documentation: [`docs/ai/`](../ai/AI_OVERVIEW.md).

## Rate limiting

Default 600 requests/minute per IP+path; 20/minute for `/auth/login`,
`/auth/register`, `/auth/refresh`. Responses carry `X-RateLimit-Limit` and
`X-RateLimit-Remaining`; `429` responses include `Retry-After`.

## Correlation

Send `X-Request-Id` / `X-Correlation-Id` to correlate logs and traces. Both are
echoed on the response; a generated `request_id` appears in every error body.
