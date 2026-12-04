# ADR-007 — JWT and OAuth2/OIDC

**Status:** Accepted
**Date:** 2026-12-03
**Deciders:** Security Engineer, Backend Lead, Principal Architect

## Context

LEDGERCORE must support two authentication modes ("BOTH"):

1. **Native** email/password for direct users, machine clients and the demo.
2. **Federated** via an external OIDC provider for enterprise customers who
   already have an IdP.

The requirement to support both is common in B2B fintech, and the failure mode
of getting it wrong is severe: building an IdP you are not qualified to run, or
conflating "authenticated" with "authorized".

## Decision

### Native authentication: short-lived JWT + rotating refresh tokens

* **Access token** — JWT (HS256), 15 min, carries `sub`, `org`, `roles`,
  `scope`, `sid`, `jti`.
* **Refresh token** — opaque-to-the-client JWT with `typ=refresh`, 14 days,
  stored **hashed** (SHA-256) so a database leak does not yield usable tokens.
* **Rotation** — every refresh issues a new pair and marks the old token used.
* **Reuse detection** — presenting an already-rotated token revokes the entire
  session family (a standard stolen-token defence).
* **Revocation** — logout inserts the access token's `jti` into
  `revoked_access_tokens`, so a stolen access token dies immediately rather than
  at expiry.

### Federated authentication: OIDC as relying party only

* LEDGERCORE is **never** an identity provider.
* Only the Authorization Code flow with PKCE is contemplated; the API accepts
  the resulting **ID token**.
* Verification: JWKS signature, exact `iss`, exact `aud`, `exp`/`nbf`/`iat` with
  bounded clock skew, and optional `nonce`.
* Asymmetric algorithms only (`RS256/384/512`, `ES256/384`, `PS256`) — enforced
  at configuration time; symmetric algorithms are rejected.

### Authorization stays local

OIDC answers *who you are*. **RBAC inside LEDGERCORE answers what you may do.**
External scopes are not trusted as permissions; the local role assignment for the
active organization governs.

## Consequences

**Positive**

* Stateless verification for the hot path, with a revocation escape hatch.
* Refresh-token reuse detection turns a stolen token into a detected incident.
* Enterprise customers can bring their own IdP without LEDGERCORE storing their
  credentials.
* Authorization policy remains entirely under our control, which is what audit
  requires.

**Negative**

* Access tokens cannot be un-issued before expiry without a deny-list lookup per
  request (implemented: one indexed `get` by `jti`).
* HS256 requires the secret to be shared across all API workers — a real
  operational pitfall observed during load testing (see below).
* OIDC verification is implemented and tested for failure modes but has not been
  exercised against a live IdP in this environment.

**Neutral**

* The `jti` deny-list grows until tokens expire; a maintenance worker prunes it.

## The multi-worker pitfall (observed, not theorised)

`config.py` generates a random `SECRET_KEY` when none is set. With
`uvicorn --workers 4`, each process generated a *different* key, so a token issued
by worker A was rejected by worker B:

```
$ python scripts/diagnose_api.py
200 sequential requests -> status 401: 200   {"error":{"code":"token_invalid"}}
```

Two lessons are now encoded in the project:

1. `docs/operations/DEPLOYMENT.md` states that `LEDGERCORE_SECRET_KEY` is
   **required** for multi-process deployments.
2. `docker-compose.yml` and the Docker image set it explicitly.

After setting a shared key, the same test returned `200: 200` and throughput rose
from 56 to 101 RPS.

## Why not sessions-only, or OIDC-only

| Alternative | Rejected because |
| --- | --- |
| Server-side sessions only | Does not satisfy the JWT requirement, and complicates horizontal scaling of stateless API replicas |
| OIDC only (no native auth) | Requires an external IdP for every deployment, including local development; breaks the "works offline, free" requirement |
| Build our own OIDC provider | Explicitly out of scope: running an IdP is a specialised security responsibility |
| Long-lived access tokens | Unacceptable blast radius on theft |
| Symmetric-only OIDC | Would require sharing the IdP's secret; rejected by configuration validation |

## Compliance

* `src/ledgercore/shared/security/` — hashing, token issuance/validation, HMAC.
* `src/ledgercore/modules/identity/` — sessions, rotation, RBAC, OIDC exchange.
* `src/ledgercore/modules/identity/oidc.py` — JWKS verification.
* Tests: `tests/security/test_security.py` — 30 tests including forged
  signature, `alg: none`, wrong audience, expiry, reuse detection and lockout.
* `docs/security/SECURITY.md` — the full threat model.
