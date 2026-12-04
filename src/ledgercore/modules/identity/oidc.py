"""OIDC token verification (Authorization Code + PKCE companion).

LEDGERCORE is a *relying party*, not an identity provider. This module only
validates tokens issued by an external, OIDC-compliant IdP:

* signature against the issuer's JWKS,
* ``iss`` and ``aud`` exact match,
* ``exp`` / ``nbf`` / ``iat`` with a bounded clock skew,
* optional ``nonce`` binding for the authorization-code flow.

PKCE itself happens in the client: the API accepts the resulting ID token.
"""

from __future__ import annotations

import time
from typing import Any

import jwt
from jwt import PyJWKClient
from jwt.exceptions import InvalidTokenError

from ledgercore.config import Settings
from ledgercore.shared.exceptions import AuthenticationError

_JWKS_CACHE: dict[str, PyJWKClient] = {}
_JWKS_TTL_SECONDS = 3600
_JWKS_FETCHED_AT: dict[str, float] = {}


def _jwks_client(settings: Settings) -> PyJWKClient:
    uri = settings.oidc_jwks_uri or f"{settings.oidc_issuer.rstrip('/')}/.well-known/jwks.json"
    now = time.time()
    cached = _JWKS_CACHE.get(uri)
    if cached is None or now - _JWKS_FETCHED_AT.get(uri, 0) > _JWKS_TTL_SECONDS:
        cached = PyJWKClient(uri, cache_keys=True, lifespan=_JWKS_TTL_SECONDS)
        _JWKS_CACHE[uri] = cached
        _JWKS_FETCHED_AT[uri] = now
    return cached


def verify_oidc_token(id_token: str, settings: Settings, *, nonce: str | None = None) -> dict[str, Any]:
    """Validate an external ID token and return its claims."""
    if not settings.oidc_enabled:
        raise AuthenticationError("OIDC integration is disabled", code="oidc_disabled")
    if not settings.oidc_issuer or not settings.oidc_audience:
        raise AuthenticationError(
            "OIDC issuer and audience must be configured", code="oidc_misconfigured"
        )
    algorithms = [a.strip() for a in settings.oidc_algorithms.split(",") if a.strip()]
    try:
        signing_key = _jwks_client(settings).get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=algorithms,
            audience=settings.oidc_audience,
            issuer=settings.oidc_issuer,
            leeway=settings.oidc_clock_skew_seconds,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except InvalidTokenError as exc:
        raise AuthenticationError(
            "OIDC token validation failed", code="oidc_token_invalid", details={"reason": str(exc)}
        ) from exc
    except Exception as exc:
        raise AuthenticationError(
            "could not validate the OIDC token", code="oidc_validation_unavailable"
        ) from exc

    if nonce is not None and claims.get("nonce") != nonce:
        raise AuthenticationError("OIDC nonce mismatch", code="oidc_nonce_mismatch")
    if claims.get("iss") != settings.oidc_issuer:
        raise AuthenticationError("OIDC issuer mismatch", code="oidc_issuer_mismatch")
    return claims
