# OPERATIONS

## Health model

| Endpoint | Kind | Checks | Used by |
| --- | --- | --- | --- |
| `/health` | Liveness | Process is up (no I/O) | Container orchestrator restart policy |
| `/ready` | Readiness | Database answers **and** schema is migrated | Load balancer / traffic gating |
| `/metrics` | Exposition | Prometheus registry | Scraper |
| `/api/v1/admin/operations` | Diagnostic | Outbox, workers, sweeper, exceptions | Operator dashboard |

Liveness deliberately avoids the database: a slow database must not trigger a
restart loop. Readiness returns `503` until migrations have run, so a new replica
never receives traffic against a half-built schema.

```bash
curl -s localhost:8000/health   # {"status":"ok","version":"1.0.0"}
curl -s localhost:8000/ready    # {"ready": true}
curl -s localhost:8000/metrics | grep ledgercore_
```

## Metrics

| Metric | Type | Labels | Alert guidance |
| --- | --- | --- | --- |
| `ledgercore_http_requests_total` | counter | method, route, status | — |
| `ledgercore_http_request_duration_seconds` | histogram | method, route | p95 > 1 s |
| `ledgercore_http_errors_total` | counter | method, route, status | 5xx rate > 1% |
| `ledgercore_transactions_total` | counter | type, status | failure ratio |
| `ledgercore_transaction_duration_seconds` | histogram | type | p95 > 500 ms |
| `ledgercore_journal_imbalance_total` | counter | — | **any increase is a P1** |
| `ledgercore_ledger_postings_total` | counter | journal_type | throughput |
| `ledgercore_payments_total` | counter | provider, status | rejection rate |
| `ledgercore_payment_provider_duration_seconds` | histogram | provider, operation | provider degradation |
| `ledgercore_webhooks_total` | counter | provider, outcome | invalid signature spike |
| `ledgercore_reservations_expired_total` | counter | — | sweep health |
| `ledgercore_reconciliation_items_total` | counter | status | exception growth |
| `ledgercore_risk_assessments_total` | counter | level | high/critical growth |
| `ledgercore_outbox_published_total` | counter | event_type | throughput |
| `ledgercore_outbox_failures_total` | counter | event_type | retry pressure |
| `ledgercore_outbox_dead_lettered_total` | counter | event_type | **any increase needs triage** |
| `ledgercore_outbox_backlog` | gauge | — | > 1000 sustained |
| `ledgercore_outbox_oldest_pending_age_seconds` | gauge | — | > 300 s |
| `ledgercore_worker_runs_total` | counter | worker, outcome | — |
| `ledgercore_worker_failures_total` | counter | worker | > 0 sustained |
| `ledgercore_worker_duration_seconds` | histogram | worker | — |
| `ledgercore_idempotency_replays_total` | counter | route | client retry behaviour |
| `ledgercore_idempotency_conflicts_total` | counter | route | **client bugs or attacks** |
| `ledgercore_database_up` / `ledgercore_redis_up` | gauge | — | 0 for > 1 min |

**No metric carries an account number, holder name or monetary amount.** Labels
are bounded-cardinality. A test asserts that an account UUID never appears in
`/metrics`.

### Suggested alerts

```yaml
- alert: LedgerImbalance
  expr: increase(ledgercore_journal_imbalance_total[5m]) > 0
  severity: critical
  summary: "A journal was rejected as unbalanced — investigate immediately"

- alert: OutboxBacklogGrowing
  expr: ledgercore_outbox_backlog > 1000
  for: 5m
  severity: warning

- alert: OutboxDeadLetters
  expr: increase(ledgercore_outbox_dead_lettered_total[15m]) > 0
  severity: warning

- alert: HighErrorRate
  expr: sum(rate(ledgercore_http_errors_total{status=~"5.."}[5m]))
        / sum(rate(ledgercore_http_requests_total[5m])) > 0.01
  for: 5m
  severity: critical

- alert: DatabaseDown
  expr: ledgercore_database_up == 0
  for: 1m
  severity: critical
```

## Workers

Four loops run in `python -m ledgercore.workers`:

| Worker | Interval | Responsibility |
| --- | --- | --- |
| `outbox_publisher` | 1 s | Claim and dispatch events (`SKIP LOCKED`) |
| `reservation_sweeper` | 5 s | Expire holds past TTL |
| `maintenance` | 60 s | Purge expired idempotency records and revoked tokens |
| `outbox_heartbeat` | 30 s | Refresh backlog gauges when idle |

Each loop is supervised: an exception is logged, counted in
`worker_failures_total`, and the loop continues after a bounded backoff
(1s → 60s). A worker never dies because one unit of work failed.

Single-pass execution for CI and smoke tests:

```bash
python -m ledgercore.workers --once
python -m ledgercore.workers --once --only outbox_publisher
```

## Runbooks

### Outbox backlog is growing

**Symptom:** `ledgercore_outbox_backlog` rising; `oldest_pending_age_seconds`
increasing.

1. Confirm the worker is alive: `GET /api/v1/admin/operations` → `workers[].status`.
2. Check `ledgercore_outbox_failures_total` by `event_type` — a single failing
   type points at one handler.
3. Inspect recent errors in `outbox_events.last_error`:
   ```sql
   SELECT event_type, count(*), max(attempts)
   FROM outbox_events WHERE status IN ('PENDING','FAILED')
   GROUP BY event_type ORDER BY 2 DESC;
   ```
4. If a handler is throwing, fix and replay dead letters:
   ```python
   OutboxPublisher(session).replay_dead_letters()
   ```
5. If the relay is simply under-provisioned, scale the worker process — claiming
   uses `SKIP LOCKED`, so multiple instances are safe.

### A journal was rejected as unbalanced

**Symptom:** `ledgercore_journal_imbalance_total` increased.

This means a bug attempted to write an unbalanced journal and was **blocked** —
no corrupt data exists. Treat it as a P1 code defect:

1. Find the request: search logs for `journal_unbalanced`.
2. Reproduce with the same payload in a test.
3. Never "fix" the data. The ledger is correct; the caller was wrong.

### Reservation appears stuck

1. `GET /api/v1/reservations?account_id=…&active_only=true`.
2. Compare `expires_at` with now.
3. If expired but still `ACTIVE`, check the sweeper:
   `python -m ledgercore.workers --once --only reservation_sweeper`.
4. Releasing manually is safe and idempotent (`POST /reservations/{id}/release`);
   double release returns `409`.

### Payment stuck in AUTHORIZING

This is expected after a provider timeout: the outcome is genuinely unknown until
the provider confirms.

1. `GET /api/v1/payments/{id}` — inspect `failure_code`.
2. If the provider later confirms, the webhook settles it.
3. If it never will, `POST /payments/{id}/cancel` releases the hold.
4. Never force a status directly; the state machine refuses it anyway.

### Webhook signature failures

1. `ledgercore_webhooks_total{outcome="invalid_signature"}` rising.
2. Verify the shared secret matches the provider's.
3. During rotation, put the old value in `LEDGERCORE_WEBHOOK_SECRET_PREVIOUS`.
4. Check the clock — a skew larger than the tolerance window (300 s) invalidates
   otherwise-correct signatures.

### Balance projection drift

**Symptom:** `GET /api/v1/admin/integrity/balances` reports `consistent: false`.

1. Capture the drift details (account, projection, ledger-derived value).
2. The **ledger is the truth**. `GET /accounts/{id}/statement` and
   `GET /ledger/entries?ledger_account_id=…` show the real movement history.
3. Do not hand-edit `customer_balances`. Rebuild it from entries and record an
   incident.

### Database connection exhaustion

1. Check `pg_stat_activity` for long-running or idle-in-transaction sessions.
2. Connection settings already apply `statement_timeout=15s`,
   `lock_timeout=5s`, `idle_in_transaction_session_timeout=60s`.
3. Ensure `pool_size × workers < max_connections`, or add PgBouncer.

## Load testing

Method and measured results. Run against a locally started API on the
development machine (Windows 11, PostgreSQL and API on the same host, so numbers
include local contention).

### Workload

`tests/performance/locustfile.py` models a back-office mix:

| Task | Weight |
| --- | --- |
| Read balance | 20 |
| Read statement | 12 |
| List transactions | 10 |
| List ledger journals | 6 |
| List accounts | 5 |
| Create transfer (idempotent) | 20 |
| Create payment | 10 |
| Transaction report | 5 |
| Health | 3 |

Every simulated user provisions its own tenant on start, so the run is
self-contained.

### Result — 4 uvicorn workers, 20 users, 90 s

```
9 035 requests, 0 failures
RPS        101.26
p50         22 ms
p95        120 ms
p99        290 ms
max      1 839 ms
```

Per endpoint:

| Endpoint | Requests | p50 | p95 |
| --- | --- | --- | --- |
| `POST /transfers` | 1 912 | 62 ms | 180 ms |
| `GET /accounts/{id}/balance` | 1 884 | 14 ms | 28 ms |
| `GET /transactions` | 940 | 26 ms | 50 ms |
| `GET /accounts/{id}/statement` | 1 132 | 30 ms | 56 ms |
| `POST /payments` | 906 | 45 ms | 120 ms |
| `GET /ledger/journals` | 566 | 26 ms | 48 ms |
| `GET /reports/transactions` | 470 | 30 ms | 52 ms |

### Result — 1 worker, 20 users, 60 s (for comparison)

```
3 353 requests, 0 failures
RPS  56.45
p50  120 ms
p95  550 ms
p99  1 200 ms
```

### Single-request baseline (no concurrency)

```
GET /health                 p50   2.13 ms
GET /metrics                p50   7.02 ms
GET /accounts/{id}/balance  p50   8.58 ms
GET /accounts/{id}/statement p50 12.57 ms
GET /transactions           p50   9.32 ms
GET /ledger/journals        p50   8.97 ms
```

The gap between 9 ms single-request and 120 ms at 20 concurrent users is
contention, not per-request overhead.

### Concurrency scaling (read endpoint, 5 s per step)

| Clients | 1 worker RPS | 1w p50 | 4 workers RPS | 4w p50 |
| --- | --- | --- | --- | --- |
| 1 | 103 | 9.5 ms | 109 | 8.9 ms |
| 2 | 153 | 12.5 ms | 211 | 8.8 ms |
| 4 | 135 | 29.0 ms | 313 | 12.2 ms |
| 8 | 127 | 61.6 ms | **347** | 25.8 ms |
| 16 | 128 | 122.1 ms | 338 | 47.0 ms |
| 32 | 124 | 248.7 ms | 260 | 104.1 ms |

### Interpretation

* **Single worker saturates at ~130 RPS.** Throughput stays flat while latency
  grows linearly — the signature of a saturated single-threaded executor, not of
  a database bottleneck.
* **Four workers reach ~347 RPS (2.7×)**, confirming the API is stateless and
  scales horizontally.
* **Beyond 8-16 clients per worker, latency climbs** while throughput plateaus:
  each request performs several database round trips, and the connection pool
  becomes the constraint.
* **Write endpoints are slower** (`POST /transfers` p50 62 ms) because they take
  row locks, serialise on the balance row, and write journal + entries +
  projections + events + audit — all in one transaction. That is the cost of
  correctness, and it is the intended trade-off.

### Reproduce

```bash
# terminal 1
uvicorn ledgercore.main:app --workers 4

# terminal 2
python scripts/bench_latency.py        # single-request baseline
python scripts/bench_concurrency.py    # scaling curve
locust -f tests/performance/locustfile.py --headless -u 20 -r 5 -t 90s \
       --host http://127.0.0.1:8000 --csv tests/performance/load
```

### Limits of these measurements

* Single host: the database competes with the API for CPU and page cache.
* No network latency between tiers.
* Locust runs on the same machine, competing for CPU with the API — the true
  client-side ceiling is understated.
* These numbers describe **scaling shape**, not production capacity.

## Maintenance tasks

| Task | Frequency | Command |
| --- | --- | --- |
| Purge expired idempotency records | automatic (worker) | — |
| Purge revoked access tokens | automatic (worker) | — |
| Integrity audit | daily | `python -m ledgercore.cli check` |
| Audit chain verification | daily | `GET /api/v1/audit/verify` |
| Backup | per policy | `pg_dump --format=custom` |
| Restore rehearsal | quarterly | restore + `cli check` |
| Dependency audit | per release | `pip-audit` |

### Retention guidance

| Table | Growth | Suggested retention |
| --- | --- | --- |
| `journal_entries` | Permanent | Never delete |
| `journals` | Permanent | Never delete |
| `audit_logs` | Permanent | Never delete |
| `outbox_events` (published) | High | 30-90 days, then archive |
| `inbox_events` | High | 30-90 days |
| `login_attempts` | Medium | 90 days |
| `idempotency_records` | Medium | 24 h (automatic) |
| `revoked_access_tokens` | Low | Until token expiry |

Archive means *move to cold storage*, never `DELETE` from the ledger tables.

## Related

* [DEPLOYMENT](DEPLOYMENT.md)
* [SECURITY](../security/SECURITY.md)
* [TEST_STRATEGY](../testing/TEST_STRATEGY.md)
