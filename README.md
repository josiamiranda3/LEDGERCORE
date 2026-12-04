# LEDGERCORE

**Financial Transaction & Core Banking Engine** — a simulated, multi-currency,
double-entry financial core built as a Python modular monolith.

> **Simulation only.** LEDGERCORE moves no real money, connects to no bank, and
> holds no regulatory certification. Every payment provider is a local
> simulation. It exists to demonstrate how a financial core *should* be built:
> exact money arithmetic, immutable double-entry bookkeeping, transactional
> consistency under concurrency, and auditable risk decisions.

---

## Why this project exists

Most "fintech demo" backends get the money handling wrong in ways that would be
catastrophic in production:

| Common shortcut | What LEDGERCORE does instead |
| --- | --- |
| `float` for amounts | `Decimal` + PostgreSQL `NUMERIC(38,12)`, per-currency scale enforced, floats rejected at the type boundary |
| A `balance` column updated with `SET balance = 500` | Append-only journal; balances are a *projection* rebuilt from entries |
| "Debit = money out" | Debit/credit meaning derives from the account class (a customer deposit is a **liability**) |
| Validation only in application code | The database itself rejects unbalanced journals and mutated history |
| Retries create duplicate transfers | `Idempotency-Key` with fingerprinting, stored responses and a unique constraint |
| Race conditions ignored | `SELECT … FOR UPDATE` in deterministic order, conditional updates, tested with real parallel sessions |
| "Exactly-once delivery" claimed | At-least-once outbox with idempotent consumers, honestly documented |

---

## Verified status

These numbers come from runs against a real PostgreSQL 16.4 instance on the
development machine, not from estimates.

| Check | Result |
| --- | --- |
| Test suite | **626 passed, 0 skipped, 0 failed** (324 core + 302 AI) |
| Coverage | **81%** overall |
| Lint (`ruff`) | **0 issues** |
| Types (`mypy`) | **0 issues in 126 files** |
| Database guards | **10/10** tamper attempts blocked |
| HTTP end-to-end | **61/61 checks** |
| Load test (Locust, 4 workers) | **9.035 requests, 0 failures, 101 RPS**, p50 22 ms / p95 120 ms / p99 290 ms |
| AI models | Random Forest ROC-AUC **0.897**; Isolation Forest Precision@300 **0.820**; forecast **+12.2%** vs baseline |
| Concurrency ceiling (single worker) | ~130 RPS; **~347 RPS with 4 workers** |

See [`IMPLEMENTATION_STATUS.md`](IMPLEMENTATION_STATUS.md) for the full,
per-phase accounting including known limitations.

---

## Quick start

### Option A — Docker (recommended)

```bash
cp .env.example .env          # local-only values; generate a real SECRET_KEY
docker compose up -d --build  # API + workers + PostgreSQL + Redis
docker compose run --rm api seed   # or: docker compose exec api python -m ledgercore.cli seed --demo
```

* API: <http://localhost:8000>
* Swagger UI: <http://localhost:8000/docs>
* Metrics: <http://localhost:8000/metrics>
* Optional dashboards: `docker compose --profile observability up -d`
  (Prometheus on `:9090`, Grafana on `:3000`)

### Option B — local Python

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"     # Windows: .venv\Scripts\pip.exe

# PostgreSQL and Redis must be reachable (see .env.example for the URLs)
cp .env.example .env

alembic upgrade head                   # create the schema
python -m ledgercore.cli seed --demo   # reference data + demo tenant
uvicorn ledgercore.main:app --reload   # http://127.0.0.1:8000/docs
python -m ledgercore.workers           # in a second terminal
```

### Demo credentials (local only)

Created by `seed --demo`, scoped to the demo tenant they own:

```
email:    demo@example.com
password: Demo#Ledger2024
```

---

## A five-minute tour

```bash
# 1. authenticate
TOKEN=$(curl -s localhost:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"demo@example.com","password":"Demo#Ledger2024"}' | jq -r .access_token)

# 2. list accounts (the demo tenant has three funded accounts)
curl -s localhost:8000/api/v1/accounts -H "Authorization: Bearer $TOKEN" | jq

# 3. inspect the ledger: every journal balances
curl -s localhost:8000/api/v1/ledger/journals -H "Authorization: Bearer $TOKEN" | jq '.items[0]'

# 4. prove the accounting equation holds
curl -s localhost:8000/api/v1/ledger/integrity -H "Authorization: Bearer $TOKEN" | jq
# -> { "journals_unbalanced": 0, "journals_unbalanced_functional": 0, "ok": true }

# 5. transfer with an idempotency key — retry it, only one transfer happens
curl -s localhost:8000/api/v1/transfers \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-key-1' \
  -d '{"source_account_id":"<id-a>","destination_account_id":"<id-b>",
       "amount":"100.00","currency":"BRL"}' | jq
```

---

## Architecture at a glance

A **modular monolith**: one deployable process, strictly separated domains.

```
src/ledgercore/
├── main.py            FastAPI app factory, middleware, lifespan
├── config.py          Typed settings (12-factor, validated)
├── bootstrap.py       Idempotent reference-data provisioning
├── cli.py             seed / simulate / check
├── api/               HTTP layer: routers, schemas, dependencies, errors
├── shared/            Cross-cutting: money, database, security, events,
│                      observability, exceptions
├── modules/           One package per bounded context
│   ├── identity/  organizations/  accounts/  currencies/
│   ├── ledger/    balances/       transactions/  idempotency/
│   ├── reversals/ reservations/   limits/     fees/
│   ├── payments/  reconciliation/ risk/       audit/
│   └── analytics/ administration/
└── workers/           Outbox relay, sweeper, maintenance
```

Dependencies point **inward**: routers → services → domain models. Modules never
reach into each other's persistence; they call services or emit events.

Deeper reading: [`docs/architecture/ARCHITECTURE.md`](docs/architecture/ARCHITECTURE.md)
and the [ten ADRs](docs/adr/).

---

## The financial core in one page

### Double-entry, enforced three times

1. **Service layer** — `LedgerService` refuses to persist a journal where
   `sum(debits) != sum(credits)`, in both the transaction and functional
   currency.
2. **Database CHECK** — `status = 'POSTED' ⇒ total_debit = total_credit`.
3. **Deferred constraint trigger** — re-verifies balance at `COMMIT`, catching
   anything inserted behind the application's back.

### Immutability, enforced by PostgreSQL

```sql
UPDATE journal_entries SET amount = 999;  -- ERROR: append-only
DELETE FROM audit_logs;                   -- ERROR: append-only
UPDATE journals SET total_debit = 0 ...;  -- ERROR: posted journal is immutable
```

Corrections happen **only** through compensating reversal journals. The
`REVERSED` status is the single legal evolution of a posted journal.

### Money never becomes a float

```python
Money(Decimal("10.50"), "BRL") + Money(Decimal("0.50"), "BRL")  # -> 11.00 BRL
Money(10.5, "BRL")            # -> InvalidAmountError
Money(Decimal("0.1"), "BRL") + Money(Decimal("0.2"), "BRL")     # -> exactly 0.30
Money(Decimal("1.00"), "BRL") + Money(Decimal("1.00"), "USD")   # -> CurrencyMismatchError
```

Precision is per currency: `JPY` has 0 decimals, `KWD` 3, `BTC` 8. An amount
with more precision than the currency allows is **rejected**, never silently
rounded.

### Concurrency is proven, not asserted

```
tests/concurrency/test_concurrency.py
  ✓ two parallel debits of the full balance: exactly one succeeds
  ✓ 8 parallel transfers: sum of balances is conserved
  ✓ 4 parallel requests with the same Idempotency-Key: one transaction created
  ✓ parallel reservations never exceed available balance
  ✓ 3 parallel release calls: exactly one wins, held value released once
  ✓ expiry racing release: hold released exactly once
  ✓ A→B and B→A in opposite directions: no deadlock
```

---

## API surface

77 endpoints under `/api/v1`, documented in Swagger at `/docs`.

| Area | Endpoints |
| --- | --- |
| Auth | `POST /auth/register`, `/login`, `/refresh`, `/logout`, `/oidc`, `GET /auth/me` |
| Accounts | `POST/GET /accounts`, `GET /accounts/{id}`, `/balance`, `/statement`, `POST /accounts/{id}/status` |
| Transactions | `POST /transfers`, `/deposits`, `/withdrawals`, `GET /transactions`, `GET /transactions/{id}`, `POST /transactions/{id}/reversals` |
| Ledger | `GET /ledger/accounts`, `/journals`, `/journals/{id}`, `/entries`, `/integrity` |
| Payments | `POST/GET /payments`, `POST /payments/{id}/capture`, `/settle`, `/cancel`, `/refunds`, `POST /webhooks/{provider}` |
| FX | `GET /currencies`, `POST /exchange/quotes`, `/exchange/conversions` |
| Limits & holds | `POST/GET /reservations`, `POST /reservations/{id}/confirm`, `/release`, `POST/GET /limits` |
| Fees | `GET/POST /fees/rules`, `POST /fees/rules/{id}/versions`, `GET /fees/assessments` |
| Reconciliation | `POST/GET /reconciliation/runs`, `GET /reconciliation/runs/{id}`, `/items`, `POST /reconciliation/items/{id}/resolve` |
| Risk | `GET /risk/assessments`, `/risk/assessments/{id}`, `/events`, `POST /risk/assessments/{id}/review` |
| Reports | `GET /reports/transactions`, `/balances`, `/fees`, `/operations`, `/daily-series` |
| Audit | `GET /audit/logs`, `GET /audit/verify` |
| Admin | `GET /admin/health`, `/ready`, `/metrics`, `/operations`, `/integrity/ledger`, `/integrity/balances` |

Full reference: [`docs/api/API_REFERENCE.md`](docs/api/API_REFERENCE.md).

---

## Testing

```bash
pytest tests -q                                  # 312 tests
pytest tests -q --cov=ledgercore --cov-report=term-missing
pytest tests/unit -q                             # fast, no database
pytest tests/concurrency -q                      # real parallel sessions
```

Integration, concurrency, security and e2e tests require PostgreSQL; they skip
cleanly with a clear message when it is unreachable.

Strategy and the full scenario matrix: [`docs/testing/TEST_STRATEGY.md`](docs/testing/TEST_STRATEGY.md).

---

## Performance (measured)

Single read request: **~9 ms** p50. Concurrency scaling for a read endpoint on
the development machine (Windows, PostgreSQL and API co-located):

| Concurrent clients | 1 worker RPS | 4 workers RPS | 4 workers p50 |
| --- | --- | --- | --- |
| 1 | 103 | 109 | 8.9 ms |
| 4 | 135 | 313 | 12.2 ms |
| 8 | 127 | 347 | 25.8 ms |
| 16 | 128 | 338 | 47.0 ms |
| 32 | 124 | 260 | 104.1 ms |

Reproduce with:

```bash
uvicorn ledgercore.main:app --workers 4 &
python scripts/bench_concurrency.py
locust -f tests/performance/locustfile.py --headless -u 20 -r 5 -t 90s --host http://127.0.0.1:8000
```

Method, analysis and limits: [`docs/operations/OPERATIONS.md`](docs/operations/OPERATIONS.md).

---

## Financial Intelligence (AI layer)

An **additive, isolated** layer that observes the core and produces analysis. It
can never create, modify or reverse a financial fact.

| Capability | What it does | Default |
| --- | --- | --- |
| Fraud detection | Deterministic rules + Random Forest + Isolation Forest | off |
| Explainability | SHAP local/global, with honest degradation | off |
| Intelligent reconciliation | Scored candidate matching (advisory) | off |
| Behavioural analytics | Windowed operational profiles per account | off |
| Forecasting | Baselines + Holt smoothing, temporal backtest | off |
| Copilot | Read-only assistant over 8 typed tools | off |
| MLOps | Registry, lifecycle gates, drift detection | off |

**Measured on synthetic data:** Random Forest ROC-AUC **0.897** (recall 0.846),
Isolation Forest Precision@300 **0.820** (2.9x over base rate), forecast improves
**+12.2%** over the moving-average baseline.

```bash
# enable and train
export LEDGERCORE_AI_ENABLED=true LEDGERCORE_AI_WORKER_ENABLED=true
python -m ledgercore.cli ai-train --activate
python -m ledgercore.workers
```

The core works identically with the AI layer disabled, broken or absent — proven
by `tests/integration/test_intelligence_integration.py::TestCoreIndependence`.

Start here: [`docs/ai/AI_OVERVIEW.md`](docs/ai/AI_OVERVIEW.md).

**Operational status:** see [FINAL_OPERATIONAL_AUDIT.md](FINAL_OPERATIONAL_AUDIT.md)
for what was validated by execution — including the local LLM (Ollama), a real
MLflow server, and the full Docker stack.

## Documentation

| Document | Contents |
| --- | --- |
| [SYSTEM_OVERVIEW](docs/architecture/SYSTEM_OVERVIEW.md) | Product scope, capabilities, what is simulated |
| [ARCHITECTURE](docs/architecture/ARCHITECTURE.md) | Modular monolith, module boundaries, request flow |
| [DOMAIN_MODEL](docs/domain/DOMAIN_MODEL.md) | Entities, aggregates, invariants |
| [ACCOUNTING_MODEL](docs/domain/ACCOUNTING_MODEL.md) | Double-entry rules, chart of accounts, reversals |
| [MULTI_CURRENCY](docs/domain/MULTI_CURRENCY.md) | Precision, FX, functional currency |
| [DATABASE_SCHEMA](docs/database/DATABASE_SCHEMA.md) | Tables, constraints, triggers, indexes |
| [API_REFERENCE](docs/api/API_REFERENCE.md) | Endpoints, payloads, error codes |
| [SECURITY](docs/security/SECURITY.md) | AuthN/AuthZ, isolation, threat model |
| [RECONCILIATION](docs/domain/RECONCILIATION.md) | Matching strategy and classification |
| [TEST_STRATEGY](docs/testing/TEST_STRATEGY.md) | Test layers and financial scenarios |
| [DEPLOYMENT](docs/operations/DEPLOYMENT.md) | Docker, configuration, production checklist |
| [OPERATIONS](docs/operations/OPERATIONS.md) | Runbooks, metrics, load-test method |
| [AI_OVERVIEW](docs/ai/AI_OVERVIEW.md) | The intelligence layer: scope, guarantees, measured results |
| [AI_ARCHITECTURE](docs/ai/AI_ARCHITECTURE.md) | How the AI layer is wired and why it is isolated |
| [AI_FRAUD_DETECTION](docs/ai/AI_FRAUD_DETECTION.md) | Rules, models, policy composition |
| [AI_COPILOT](docs/ai/AI_COPILOT.md) | Tools, guardrails, LLM options |
| [AI evaluation & tests](docs/ai/AI_EVALUATION.md) | Measured metrics and protocol |
| [ADRs](docs/adr/) | 20 architecture decision records (10 core + 10 AI) |

---

## Known limitations

Stated plainly, because a portfolio project that hides its edges is not
credible:

* **Simulated providers only.** No real PSP, acquirer or bank integration.
* **No distributed transaction across services.** Consistency is guaranteed
  within one PostgreSQL database; the system is a single logical unit.
* **Outbox delivery is at-least-once.** Consumers are idempotent; exactly-once
  is not claimed because it is not technically guaranteed end to end.
* **OIDC is implemented but untested against a live IdP** in this environment
  (no provider credentials available). The verification code path is exercised
  only for its failure modes.
* **The optional ML model ships disabled** and, when enabled, only *adds* an
  anomaly signal to a deterministic score. It never blocks or reverses money.
* **Load numbers are from a single development machine** with the database on
  the same host; they indicate scalability shape, not production capacity.

---

## License

MIT. See the `pyproject.toml` metadata. This is portfolio and educational
software: **do not use it to move real money.**
