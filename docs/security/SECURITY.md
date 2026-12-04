# SECURITY

## Scope and honest limitations

This document describes the controls implemented in LEDGERCORE and the threats
they address. It is a **portfolio-grade** security posture, not a certified
one: there is no external audit, no pen-test report and no compliance
attestation. The system handles no real money and stores no real customer data.

## Threat model

| Threat | Control |
| --- | --- |
| Credential theft | Argon2id hashing, rotation with reuse detection, lockout |
| Token forgery / replay | Signed JWTs, issuer + audience + expiry validation, revocable access tokens |
| Cross-tenant data access | Tenant derived from the token; every query filtered; foreign rows indistinguishable from missing |
| Privilege escalation | Tenant-scoped RBAC checked per endpoint |
| Brute force | Progressive lockout plus per-IP rate limiting |
| Duplicate money movement | Idempotency keys with payload fingerprinting |
| Tampered financial history | Database triggers make postings and audit records append-only |
| Tampered audit trail | Hash chain over record content + predecessor |
| Forged webhooks | HMAC-SHA256 over the raw body with a replay window |
| Secret leakage in logs | Recursive redaction before any sink |
| SQL injection | Parameterised queries via SQLAlchemy; no string-built SQL on user input |
| Denial of service | Rate limiting, bounded page sizes, statement and lock timeouts |
| Information disclosure in errors | One envelope; internals never returned |

### Explicitly out of scope

* Regulatory compliance (PCI-DSS, PSD2, LGPD/GDPR program) — not implemented.
* WAF, DDoS protection at the edge — an infrastructure concern.
* Data-at-rest encryption and key management — delegated to the platform.
* Supply-chain attestation — `pip-audit` runs in CI, but there is no SBOM
  signing or provenance chain.
* Physical and personnel security — out of scope by definition.

## Authentication

### Password storage

Argon2id, with parameters configurable per environment
(`time_cost=3`, `memory_cost=64 MiB`, `parallelism=2` by default).

* Every hash uses a fresh 16-byte salt.
* An optional server-side **pepper** is mixed in before hashing, so a database
  dump alone is not enough to mount an offline attack.
* Verification is constant-time.
* A pre-computed dummy hash is verified when the user does not exist, so an
  unknown email takes the same time as a wrong password — no user enumeration by
  latency.
* `needs_rehash` supports transparent parameter upgrades.

### Password policy

Minimum 10 characters, mixed case, at least one digit. Enforced at registration
and on change.

### Lockout

After `LEDGERCORE_MAX_FAILED_LOGIN_ATTEMPTS` (default 8) consecutive failures,
the account is locked for `LEDGERCORE_FAILED_LOGIN_LOCKOUT_SECONDS` (default
900). Every attempt is recorded in `login_attempts` with IP, user agent and
reason for later analysis.

### Tokens

| Property | Access token | Refresh token |
| --- | --- | --- |
| Lifetime | 15 min | 14 days |
| Type claim (`typ`) | `access` | `refresh` |
| Stored server-side | SHA-256 hash only (deny-list on logout) | SHA-256 hash |
| Rotation | — | On every refresh |

Validation enforces signature, `iss`, `aud`, `exp`, `iat`, `nbf` and the `typ`
claim. `alg: none` and algorithm confusion are rejected because the algorithm is
taken from configuration, never from the token header.

**Rotation with reuse detection.** Presenting a refresh token that was already
rotated is treated as evidence of theft: the entire session family is revoked
and the caller receives `refresh_reuse_detected`. This is covered by a test.

**Revocation.** Logout revokes the refresh-token family and inserts the access
token's `jti` into `revoked_access_tokens`, so a stolen access token dies
immediately rather than at expiry.

## OAuth2 / OIDC

LEDGERCORE is a **relying party**, never an identity provider.

* Only the Authorization Code flow with PKCE is contemplated; the API accepts
  the resulting ID token.
* Validation: JWKS signature, exact `iss`, exact `aud`, `exp`/`nbf`/`iat` with
  bounded clock skew, and optional `nonce` binding.
* OIDC authenticates; **authorization stays in LEDGERCORE's RBAC**.
* Asymmetric algorithms only (`RS256/384/512`, `ES256/384`, `PS256`) — symmetric
  algorithms are rejected at configuration time.

**Caveat:** the verification path is implemented and unit-tested for its failure
modes, but has not been exercised against a live IdP in this environment
(no provider credentials were available). This is stated in
[IMPLEMENTATION_STATUS](../../IMPLEMENTATION_STATUS.md).

## Authorization

### RBAC

| Role | Capabilities |
| --- | --- |
| `OWNER` | Everything, including member management and admin |
| `ADMIN` | Operations + member management + reconciliation |
| `OPERATOR` | Accounts, transactions, payments, reservations, FX |
| `ANALYST` | Read + reports + risk read |
| `AUDITOR` | Read + audit trail + reconciliation read |
| `VIEWER` | Read only |

Permissions are fine-grained strings (`account:read`, `transaction:write`,
`risk:review`, `audit:read`, …) resolved from the role held **in the active
organization**. A user with `ADMIN` in one tenant has no rights in another.

### Tenant isolation

The active organization comes from the access token, never from the request.

```python
def get_organization_id(principal: Principal) -> uuid.UUID:
    if principal.organization_id is None:
        raise AuthorizationError("organization context required")
    return principal.organization_id
```

Services additionally verify ownership and return `404` — not `403` — for
another tenant's resource, so the API never confirms that a foreign identifier
exists.

Covered by tests: `test_account_of_other_tenant_is_not_found`,
`test_cannot_read_other_tenant_account`, `test_cross_tenant_posting_rejected`.

## Input validation

* Pydantic v2 models on every request; unknown fields rejected.
* JSON numbers are coerced to `Decimal` immediately — a float never reaches the
  money layer.
* Currency codes validated against a strict pattern and normalised.
* Page sizes capped; date ranges validated.
* Database-level check constraints are the second line of defence.

## Webhook security

```
X-Webhook-Signature: t=1735689600,v1=<hex hmac-sha256 of "{t}.{body}">
```

* HMAC over the **raw body** — the parsed payload is never trusted.
* Timestamp tolerance (default 300 s) prevents replay.
* Comparison uses `hmac.compare_digest` (constant time).
* A previous secret is accepted during rotation windows.
* Verified events are deduplicated by `(provider_code, external_event_id)`, so a
  replayed webhook is acknowledged but not re-applied.

## Idempotency as a safety control

Beyond convenience, idempotency prevents a class of financial incident:
duplicate charging caused by client retries after a network timeout.

Because the record is committed in the same transaction as the effect, a crash
between the two is impossible; and because `(scope, key)` is unique, two
concurrent retries cannot both execute.

## Audit trail integrity

Each `audit_logs` row stores:

```
entry_hash = SHA-256(canonical(organization, sequence, actor, action,
                               resource, outcome, occurred_at,
                               before_state, after_state, previous_hash))
```

`GET /audit/verify` recomputes the chain and reports the first broken link.
Combined with the append-only trigger, both modification and deletion are
detectable.

Sensitive fields (`password`, `token`, `secret`, `api_key`, `card_number`, …)
are stripped before an audit record is written, and state snapshots pass through
the same recursive redaction used for logs.

## Logging and metrics hygiene

* Structured JSON logs with `request_id` and `correlation_id`.
* Recursive redaction of any key in a deny-list, at any nesting depth (bounded
  to prevent pathological structures).
* **Metrics carry no PII or financial values**: labels are route templates,
  status codes, currencies and event types only. Verified by a test that asserts
  an account UUID never appears in `/metrics`.
* Error responses never include stack traces or SQL; the `request_id` is the
  bridge to the server-side detail.

## Transport and configuration

* TLS termination is expected at the proxy; `--proxy-headers` is enabled in the
  container so `X-Forwarded-*` is honoured correctly.
* Secrets come from the environment; `.env` is git-ignored and `.env.example`
  contains only local placeholders.
* In `production`, settings validation **refuses to start** with `debug=true` or
  a secret key shorter than 48 characters, and requires a JWKS URI when OIDC is
  enabled.
* The provided `docker-compose.yml` credentials are local development values,
  labelled as such.

## Rate limiting

Redis-backed token bucket per `(IP, path)`, with a per-process fallback when
Redis is unavailable. It fails **open** on Redis errors by design: rate limiting
protects availability, so it must not become the outage itself. Auth endpoints
get a much lower limit than the general API.

## Database security posture

* The application connects with a least-privilege role (owner of its schema, no
  superuser).
* All statements are parameterised.
* `statement_timeout` (15 s), `lock_timeout` (5 s) and
  `idle_in_transaction_session_timeout` are set on every connection, so a stuck
  transaction cannot pin resources indefinitely.
* Financial history is protected by triggers, which apply equally to the
  application and to any human with SQL access.

## Dependency and code scanning (CI)

| Tool | Purpose | Blocking? |
| --- | --- | --- |
| `pip-audit` | Known CVEs in dependencies | No (reported; triaged in an issue) |
| `bandit` | Static security analysis | Yes, for high/medium findings |
| Secret pattern scan | AWS keys, PEM private keys | Yes |
| `.env` guard | Fails if `.env` is tracked | Yes |

## Secure defaults

| Setting | Default | Rationale |
| --- | --- | --- |
| `docs_enabled` | `true` locally | Disabled or protected in production |
| CORS origins | none in non-local environments | No implicit cross-origin trust |
| `rate_limit_enabled` | `true` | On by default |
| `idempotency_ttl_hours` | 24 | Long enough to cover retry windows |
| Webhook tolerance | 300 s | Short enough to block replay |
| `risk_block_on_critical` | `true` | Fails safe on critical risk |

## Verification

```bash
pytest tests/security -q                  # 30 security tests
bandit -r src/ledgercore -ll               # static analysis
python scripts/verify_db_guards.py         # 10 tamper checks
```

Security tests cover: Argon2id properties, salted hashes, weak-password
rejection, forged/expired/wrong-audience/`alg:none` tokens, refresh reuse,
lockout, user-enumeration resistance, tenant isolation, RBAC scoping, webhook
signature forgery and body tampering, float coercion and log redaction.

## Financial Intelligence layer

The AI layer has an extended threat model in
[`docs/ai/AI_SECURITY.md`](../ai/AI_SECURITY.md). Summary of the added controls:

| Control | Mechanism |
| --- | --- |
| Copilot cannot move money | No write tool exists in the registry |
| Prompt injection | Fencing + 12 detection patterns + output screening (capability denial is primary) |
| Tenant isolation | Organization from token; tested for scoring, behaviour, copilot |
| Model governance | DB CHECK prevents serving an unapproved model |
| No arbitrary SQL | No dynamic SQL anywhere in the layer |
| No PII in metrics | Bounded labels only; a test asserts account UUIDs never appear |
| External LLM | Explicit opt-in required (`ai_copilot_allow_external_llm`) |

All AI endpoints use the same `require(...)` RBAC dependency as the core — not a
parallel authorization mechanism.

## Related

* [ADR-005 Idempotent transactions](../adr/ADR-005-idempotent-transactions.md)
* [ADR-007 JWT and OAuth2/OIDC](../adr/ADR-007-jwt-oidc.md)
* [OPERATIONS](../operations/OPERATIONS.md)
