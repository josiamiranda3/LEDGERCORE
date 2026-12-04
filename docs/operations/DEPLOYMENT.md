# DEPLOYMENT

## Prerequisites

| Component | Version | Notes |
| --- | --- | --- |
| Python | 3.12+ | 3.13 is untested |
| PostgreSQL | 16.x | 14+ likely works; 16 is what is tested |
| Redis | 7.x | 5.x works with a RESP2 warning (see below) |
| Docker | 24+ | Optional, for the containerised path |

### Redis 5.x caveat

With Redis 5 the `redis-py` client logs:

```
Server/proxy does not support HELLO (RESP3). Falling back to RESP2.
```

This is harmless: the rate limiter uses only `INCR`/`EXPIRE`. To silence it, set
`protocol=2` explicitly when constructing the client. Redis 7 avoids it.

## Configuration

All settings come from the environment with the `LEDGERCORE_` prefix. See
[`.env.example`](../../.env.example) for the complete list with defaults.

### Required in every environment

| Variable | Why |
| --- | --- |
| `LEDGERCORE_DATABASE_URL` | `postgresql+psycopg://user:pass@host:port/db` |
| `LEDGERCORE_SECRET_KEY` | ≥ 32 chars (≥ 48 in production). **Must be identical across all API workers.** |

### Strongly recommended

| Variable | Default | Guidance |
| --- | --- | --- |
| `LEDGERCORE_ENVIRONMENT` | `local` | Set `production` to enable hardening checks |
| `LEDGERCORE_REDIS_URL` | local | Shared rate limiting |
| `LEDGERCORE_LOG_JSON` | `true` | Keep JSON in any collected environment |
| `LEDGERCORE_WEBHOOK_SECRET_CURRENT` | dev value | Generate a real `whsec_…` |
| `LEDGERCORE_FUNCTIONAL_CURRENCY` | `BRL` | The reporting currency |

### The multi-worker pitfall

`config.py` generates a random `SECRET_KEY` when none is supplied:

```python
secret_key: str = Field(default_factory=lambda: secrets.token_urlsafe(48))
```

That default is convenient for `uvicorn --reload` and fatal for
`uvicorn --workers 4`: each process would mint its own key, so a token issued by
worker A is rejected by worker B with `401 token_invalid`.

**This was observed during load testing**, not theorised: with four workers and
no explicit key, every request failed with `token_invalid`. The fix is to always
set `LEDGERCORE_SECRET_KEY` in any multi-process deployment (the Docker image and
`docker-compose.yml` both do).

## Docker Compose (recommended)

```bash
cp .env.example .env
# generate a real secret and put it in .env
python -c "import secrets; print(secrets.token_urlsafe(48))"

docker compose up -d --build
docker compose run --rm api seed    # reference data
docker compose run --rm api seed --demo  # + demo tenant
```

Services:

| Service | Port | Purpose |
| --- | --- | --- |
| `api` | 8000 | HTTP API (2 uvicorn workers by default) |
| `workers` | — | Outbox relay, sweeper, maintenance |
| `postgres` | 55432→5432 | Source of truth |
| `redis` | 56380→6379 | Rate limiting and coordination |
| `prometheus` | 9090 | Profile `observability` |
| `grafana` | 3000 | Profile `observability` |

```bash
docker compose logs -f api workers
docker compose down          # keep volumes
docker compose down -v       # delete data
```

## Bare-metal / VM

```bash
python -m venv /opt/ledgercore/.venv
/opt/ledgercore/.venv/bin/pip install -e ".[dev]"   # or the built wheel

export LEDGERCORE_ENVIRONMENT=production
export LEDGERCORE_DATABASE_URL=postgresql+psycopg://ledgercore:***@db:5432/ledgercore
export LEDGERCORE_SECRET_KEY="$(cat /run/secrets/ledgercore_secret)"

/opt/ledgercore/.venv/bin/alembic upgrade head

# API
/opt/ledgercore/.venv/bin/uvicorn ledgercore.main:app \
    --host 0.0.0.0 --port 8000 --workers 4 --proxy-headers

# Workers (separate process / unit)
/opt/ledgercore/.venv/bin/python -m ledgercore.workers
```

### systemd sketch

```ini
[Unit]
Description=LEDGERCORE API
After=network-online.target postgresql.service redis.service

[Service]
Type=simple
User=ledgercore
WorkingDirectory=/opt/ledgercore
EnvironmentFile=/etc/ledgercore/ledgercore.env
ExecStart=/opt/ledgercore/.venv/bin/uvicorn ledgercore.main:app \
    --host 0.0.0.0 --port 8000 --workers 4 --proxy-headers --no-access-log
Restart=always
RestartSec=5
# Hardening
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/ledgercore/var

[Install]
WantedBy=multi-user.target
```

Mirror the same unit for `python -m ledgercore.workers` with a distinct
`Description`.

## Migrations

```bash
alembic upgrade head        # apply all
alembic current             # what is applied
alembic history --verbose   # the chain
alembic downgrade -1        # one step back (guards included)
alembic check               # assert models == schema
```

Migrations run automatically in the container entrypoint before the API starts.
In a multi-replica deployment, run them **once** as a separate job
(`docker compose run --rm api migrate`) rather than from every replica.

## Kubernetes notes

`/health` is a liveness probe (no database). `/ready` is a readiness probe
(database + schema present); it returns `503` until migrations have run, which
keeps traffic off a not-yet-ready replica.

```yaml
livenessProbe:
  httpGet: { path: /health, port: 8000 }
  periodSeconds: 30
readinessProbe:
  httpGet: { path: /ready, port: 8000 }
  periodSeconds: 10
  failureThreshold: 6
```

Required environment for a multi-replica deployment:

* `LEDGERCORE_SECRET_KEY` from a Secret (identical across replicas).
* `LEDGERCORE_DATABASE_URL` pointing at a pooler (PgBouncer in transaction mode
  works; statement-level settings must move to the pooler config).
* `LEDGERCORE_REDIS_URL` shared, so rate limits are global.

## Production checklist

- [ ] `LEDGERCORE_SECRET_KEY` set, ≥ 48 chars, stored in a secret manager.
- [ ] `LEDGERCORE_ENVIRONMENT=production` (enables startup hardening).
- [ ] `LEDGERCORE_DEBUG=false`.
- [ ] Database credentials are least-privilege and rotated.
- [ ] TLS terminated at the proxy; `--proxy-headers` enabled.
- [ ] `LEDGERCORE_LOG_JSON=true` and logs shipped to a collector.
- [ ] Metrics scraped; alerts on outbox backlog, worker failures and 5xx rate.
- [ ] Backups configured **and a restore rehearsed**.
- [ ] `LEDGERCORE_RATE_LIMIT_ENABLED=true` with shared Redis.
- [ ] Webhook secrets generated and rotated on a schedule.
- [ ] `alembic upgrade head` executed as a pre-deploy job.
- [ ] `/ready` gated in the load balancer.
- [ ] Worker process supervised independently from the API.
- [ ] Retention/archival policy defined for `outbox_events`, `inbox_events`,
      `login_attempts`.

## Scaling guidance

Measured on the development machine (read endpoint, see
[OPERATIONS](OPERATIONS.md#load-testing)):

| Workers | Peak RPS | p50 @ 8 clients |
| --- | --- | --- |
| 1 | ~130 | 62 ms |
| 4 | ~347 | 26 ms |

Beyond ~4 workers per host, the database connection pool becomes the limit:
size `LEDGERCORE_DB_POOL_SIZE × workers` against PostgreSQL's
`max_connections`, or introduce PgBouncer. Writes to the *same* account
serialise by design (row locks), so write throughput scales with account
cardinality, not with worker count.

## Backups

The database is the only durable state that matters (Redis holds no
authoritative data).

```bash
pg_dump --format=custom --no-owner \
  --file=ledgercore-$(date +%F).dump "$LEDGERCORE_DATABASE_URL"

pg_restore --clean --if-exists --no-owner \
  --dbname="$LEDGERCORE_DATABASE_URL" ledgercore-2026-12-04.dump
```

After any restore, verify integrity before serving traffic:

```bash
python -m ledgercore.cli check     # ledger + balance consistency, per tenant
curl -s localhost:8000/api/v1/audit/verify -H "Authorization: Bearer $TOKEN"
```

## Rollback

| Change | Rollback |
| --- | --- |
| Application code | Redeploy the previous image |
| Additive migration | Safe to leave; the old code ignores new columns |
| Destructive migration | `alembic downgrade -1` **before** rolling back code |
| Bad deployment | Roll back the image, then re-run `alembic check` |

Financial data is never deleted by a rollback; append-only tables make the
history safe across schema reversals.

## Related

* [OPERATIONS](OPERATIONS.md) — runbooks and metrics
* [SECURITY](../security/SECURITY.md) — hardening details
