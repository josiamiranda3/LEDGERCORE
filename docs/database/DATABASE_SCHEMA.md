# DATABASE_SCHEMA

PostgreSQL 16 is the **source of truth** for every financial fact
([ADR-003](../adr/ADR-003-postgresql-source-of-truth.md)). Redis is a
coordination aid and never holds authoritative state.

## Totals (generated from the live metadata)

| Metric | Count |
| --- | --- |
| Tables | 71 (56 core + 15 AI) |
| Columns | 807 |
| Foreign keys | 78 |
| Check constraints | 108 |
| Unique constraints | 35 |
| Indexes | 162 |

Reproduce with:

```bash
python -c "from ledgercore.models_registry import Base; print(len(Base.metadata.tables))"
alembic check   # must report no drift
```

## Design conventions

* **Primary keys**: UUID, generated in Python so identifiers are known before a
  flush.
* **Tenancy**: every financial table carries `organization_id`; queries always
  filter on it.
* **Time**: `TIMESTAMP WITH TIME ZONE` everywhere. Naive datetimes are rejected
  by the column type itself.
* **Money**: `NUMERIC(38,12)`; rates `NUMERIC(38,18)`. Never `float`.
* **Enumeration**: `VARCHAR` + `CHECK` rather than native `ENUM`, so adding a
  value is a constraint change, not a type migration.
* **Immutability**: append-only tables carry database triggers, not just
  application discipline.
* **No cascading deletes on financial history**: `ON DELETE RESTRICT` is used
  wherever a delete could destroy auditability.

## Tables by domain

### Identity & tenancy

| Table | Purpose | Notable constraints |
| --- | --- | --- |
| `users` | Principals | unique `email`; `status` in ACTIVE/SUSPENDED/DISABLED |
| `sessions` | Login sessions | unique `refresh_token_hash`; revocation fields |
| `refresh_tokens` | Rotation chain | unique `token_hash`, unique `jti` |
| `revoked_access_tokens` | Access-token deny-list | PK `jti` |
| `login_attempts` | Brute-force telemetry | index on `(email, attempted_at)` |
| `roles` / `permissions` / `role_permissions` | RBAC catalogue | unique `code` |
| `user_roles` | Tenant-scoped role grants | unique `(user_id, role_id, organization_id)` |
| `organizations` | Tenants | unique `slug`; country/currency length checks |
| `memberships` | User ↔ org | unique `(organization_id, user_id)`; role check |
| `organization_limits` | Org caps | unique scope tuple |

### Accounts & currency

| Table | Purpose | Notable constraints |
| --- | --- | --- |
| `currencies` | ISO metadata | exponent 0–18; unique `code` |
| `exchange_rate_sources` | Feed registry | unique `code` |
| `exchange_rates` | Append-only quotations | `rate > 0`; base ≠ quote; unique `(source, pair, quoted_at)` |
| `exchange_quotes` | Frozen priced quotes | positive amounts; status check |
| `account_products` | Product templates | unique `(organization_id, code)` |
| `accounts` | Customer accounts | unique `account_number`; status/type checks |
| `account_holders` | Ownership links | ownership percentage 0–100 |
| `account_status_history` | Append-only status trail | — |

### Ledger (the core)

| Table | Purpose | Notable constraints |
| --- | --- | --- |
| `ledger_accounts` | Chart of accounts | unique `(organization_id, code, currency)`; class/nature checks |
| `journals` | Accounting operations | **`POSTED ⇒ total_debit = total_credit`**; **`POSTED ⇒ functional balance`**; unique `(organization_id, journal_number)` |
| `journal_entries` | Debit/credit lines | `amount > 0`; unique `(journal_id, line_number)` |
| `account_balances` | Ledger projection | totals ≥ 0; optimistic `version` |
| `balance_snapshots` | Point-in-time captures | index on `(ledger_account_id, captured_at)` |
| `journal_sequences` | Gapless per-org numbering | PK `organization_id` |

### Transactions & idempotency

| Table | Purpose | Notable constraints |
| --- | --- | --- |
| `transactions` | Business money movements | 10 checks incl. `reversed_amount ≤ amount`, distinct accounts; unique `(organization_id, idempotency_key)` |
| `transaction_events` | Append-only lifecycle | unique `(transaction_id, sequence)` |
| `idempotency_records` | Key claims + stored responses | **unique `(scope, key)`** |

### Balances, holds, limits, fees

| Table | Purpose | Notable constraints |
| --- | --- | --- |
| `customer_balances` | Spendable projection | **`available = ledger − reserved − blocked`** |
| `balance_history` | Append-only movement trail | index on `(account_id, occurred_at)` |
| `reservations` | Holds | `amount > 0`; unique `(organization_id, reference_type, reference_id)` |
| `reservation_events` | Append-only hold trail | unique `(reservation_id, sequence)` |
| `transaction_limits` | Cap definitions | unique scope tuple; amount/count > 0 |
| `limit_usage` | Rolling consumption | unique `(limit_id, period_key)` |
| `fee_rules` / `fee_rule_versions` | Versioned pricing | unique `(fee_rule_id, version)`; rate ∈ [0,1] |
| `fee_exemptions` | Waivers | — |
| `fee_assessments` | Frozen applied fees | fee ≥ 0; references the version used |

### Payments

| Table | Purpose | Notable constraints |
| --- | --- | --- |
| `payment_orders` | Payment intents | `refunded_amount ≤ amount`; status check; unique idempotency key |
| `payment_attempts` | Per-provider calls | unique `(payment_id, attempt_number, operation)` |
| `refunds` | Full/partial refunds | `amount > 0`; unique `(organization_id, idempotency_key)` |
| `provider_configs` | Simulated providers | unique `code`; failure rate ∈ [0,1] |
| `webhook_events` | Inbound webhooks | **unique `(provider_code, external_event_id)`** |

### Reconciliation, risk, audit

| Table | Purpose | Notable constraints |
| --- | --- | --- |
| `reconciliation_runs` | Run headers + counters | period ordering; status check |
| `reconciliation_items` | Classified records | status check; confidence ∈ [0,1] |
| `reconciliation_exception_logs` | Manual resolution trail | unique `(item_id, occurred_at)` |
| `risk_rules` | Detection rules | severity/weight checks |
| `risk_assessments` | Explainable scores | **score 0–100**; level/decision enums |
| `risk_events` | Per-rule evidence | severity check |
| `audit_logs` | Hash-chained trail | sequence > 0; actor/outcome enums |

### Financial Intelligence (15 tables)

All prefixed `ai_`, all tenant-scoped, none writable by the core.

| Table | Purpose | Notable constraints |
| --- | --- | --- |
| `ai_models` | Model identity | unique `(organization_id, code)`; kind check |
| `ai_model_versions` | Immutable artefacts + lifecycle | **`serving ⇒ APPROVED/ACTIVE`**; unique `(model_id, version)` |
| `ai_dataset_versions` | Dataset provenance | unique `(name, version)` |
| `ai_training_runs` | Every training attempt | status check |
| `ai_evaluations` | Metrics + baseline per split | status check |
| `ai_predictions` | Scores per subject | **unique `(model_code, subject_type, subject_id)`**; score 0–100 |
| `ai_explanations` | SHAP attributions | method check |
| `ai_risk_alerts` | Actionable alerts | severity/status checks; score range |
| `ai_behavioral_profiles` | Windowed profiles | unique `(org, account, window_name, window_end)` |
| `ai_reconciliation_candidates` | Suggested matches | **unique `(org, external_reference, internal_payment_id)`**; score 0–1 |
| `ai_forecasts` | Forecast series | horizon 1–365 |
| `ai_drift_events` | Detected distribution shift | kind/severity checks |
| `ai_conversations` | Copilot conversations | status check |
| `ai_messages` | Conversation turns | unique `(conversation_id, sequence)` |
| `ai_tool_executions` | Tool audit trail | indexed by org + time |

### Events & analytics

| Table | Purpose | Notable constraints |
| --- | --- | --- |
| `outbox_events` | Transactional outbox | unique `deduplication_key`; status check |
| `inbox_events` | Consumer dedup | **unique `(consumer, event_id)`** |
| `dead_letter_events` | Exhausted retries | unique `outbox_event_id` |
| `analytics_snapshots` | Cached aggregates | period ordering |
| `reporting_jobs` | Async report tracking | status check |

## Database-level guards (migration `0002_ledger_guards`)

Installed as triggers so they hold regardless of the client:

| Guard | Trigger | Effect |
| --- | --- | --- |
| Entries append-only | `trg_journal_entries_no_update` / `_no_delete` | `UPDATE`/`DELETE` → `restrict_violation` |
| Journal immutability | `trg_journals_guard_update` | Monetary fields frozen; only `POSTED → REVERSED` allowed |
| Journal deletability | `trg_journals_guard_delete` | Posted journals cannot be deleted |
| Audit append-only | `trg_audit_logs_no_update` / `_no_delete` | Tampering blocked |
| Balance sanity | `trg_account_balances_non_negative` | Negative totals rejected |
| Commit-time balance | `trg_journal_entries_balanced` (deferred) | Any inserted journal is verified at `COMMIT` |

The DDL lives in `src/ledgercore/shared/database/guards.py` so the migration and
the test bootstrap execute identical statements — the tested schema cannot drift
from the deployed one.

Verify them yourself:

```bash
python scripts/verify_db_guards.py   # 10/10 checks
```

## Indexing rationale

Indexes exist for measured access paths, not by habit:

| Index | Serves |
| --- | --- |
| `ix_journal_entries_account_created` | Account statements |
| `ix_journals_org_posted` | Period reports |
| `ix_transactions_org_status_created` | Transaction lists and analytics |
| `ix_outbox_pending (status, available_at, sequence)` | Relay claim |
| `ix_reservations_expiring (status, expires_at)` | Sweeper |
| `ix_reconciliation_items_run_status` | Exception dashboards |
| partial `ix_transactions_org_completed` | Completed-volume aggregates |

## Migrations

```bash
alembic upgrade head      # apply
alembic current           # inspect
alembic check             # assert no model/schema drift
alembic revision --autogenerate -m "message"
```

`migrations/env.py` renders custom column types (`TZDateTime`, JSONB, UUID) as
portable SQLAlchemy constructs, so generated migrations stand alone without
importing application code.

## Timezone handling

* The server connection sets `timezone=UTC`.
* `TZDateTime` rejects naive datetimes on bind.
* Results are returned as aware UTC.
* The API accepts offset-aware ISO-8601 and rejects naive strings.

## Referential integrity policy

| Relationship | Policy | Reason |
| --- | --- | --- |
| journal_entries → journals | `RESTRICT` | An entry without its journal is meaningless |
| journals → organizations | `RESTRICT` | Tenants with books cannot be deleted |
| accounts → organizations | `RESTRICT` | Same |
| refresh_tokens → sessions | `CASCADE` | Session-scoped credentials |
| inbox_events | no FK | Deliberately decoupled from producers |
| audit_logs | no FK | The trail must outlive its subjects |

## Related

* [ACCOUNTING_MODEL](../domain/ACCOUNTING_MODEL.md)
* [ADR-003 PostgreSQL as source of truth](../adr/ADR-003-postgresql-source-of-truth.md)
