"""Password hashing, JWT issuance/validation and webhook signing."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from ledgercore.config import Settings, get_settings
from ledgercore.shared.exceptions import AuthenticationError

__all__ = [
    "TokenClaims",
    "TokenPair",
    "TokenType",
    "create_access_token",
    "create_refresh_token",
    "decode_token",
    "generate_webhook_secret",
    "hash_password",
    "hash_token",
    "needs_rehash",
    "sign_payload",
    "verify_password",
    "verify_signature",
]

TokenType = Literal["access", "refresh"]

#: A pre-computed Argon2 hash used to equalize timing on unknown users,
#: preventing user-enumeration through response latency.
_DUMMY_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=2$"
    "c29tZXNhbHRmb3J0aW1pbmc$3f9nQ0m1oQ0J0m7Q0m1oQ0J0m7Q0m1oQ0J0m7Q0m1oQ0"
)


def _hasher(settings: Settings | None = None) -> PasswordHasher:
    settings = settings or get_settings()
    return PasswordHasher(
        time_cost=settings.argon2_time_cost,
        memory_cost=settings.argon2_memory_cost,
        parallelism=settings.argon2_parallelism,
        hash_len=32,
        salt_len=16,
    )


def hash_password(password: str, settings: Settings | None = None) -> str:
    """Argon2id hash of ``password`` (optionally peppered)."""
    if not password:
        raise ValueError("password must not be empty")
    settings = settings or get_settings()
    payload = f"{password}{settings.password_pepper}" if settings.password_pepper else password
    return _hasher(settings).hash(payload)


def verify_password(
    password: str, password_hash: str, settings: Settings | None = None
) -> bool:
    """Constant-time verification; never raises for a wrong password."""
    settings = settings or get_settings()
    payload = f"{password}{settings.password_pepper}" if settings.password_pepper else password
    try:
        return _hasher(settings).verify(password_hash, payload)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str, settings: Settings | None = None) -> bool:
    try:
        return _hasher(settings).check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def burn_password_check(password: str, settings: Settings | None = None) -> None:
    """Consume Argon2 time so unknown-user logins are not measurably faster."""
    with contextlib.suppress(Exception):
        _hasher(settings).verify(_DUMMY_HASH, password)


def hash_token(token: str) -> str:
    """SHA-256 digest used to store refresh/access tokens at rest."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class TokenClaims:
    subject: str
    token_type: TokenType
    jti: str
    issuer: str
    audience: str
    issued_at: datetime
    expires_at: datetime
    organization_id: str | None = None
    roles: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ()
    session_id: str | None = None
    raw: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str
    refresh_token: str
    access_expires_at: datetime
    refresh_expires_at: datetime
    token_type: str = "Bearer"


def _encode(
    subject: str,
    token_type: TokenType,
    ttl_seconds: int,
    *,
    settings: Settings,
    organization_id: str | None = None,
    roles: tuple[str, ...] = (),
    scopes: tuple[str, ...] = (),
    session_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> tuple[str, datetime, str]:
    now = datetime.now(UTC)
    now = now.replace(microsecond=0)  # JWT timestamps have second precision
    expires_at = now + timedelta(seconds=ttl_seconds)
    jti = str(uuid.uuid4())
    payload: dict[str, Any] = {
        "sub": subject,
        "typ": token_type,
        "jti": jti,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    if organization_id:
        payload["org"] = organization_id
    if roles:
        payload["roles"] = list(roles)
    if scopes:
        payload["scope"] = " ".join(scopes)
    if session_id:
        payload["sid"] = session_id
    if extra:
        payload.update(extra)
    token = jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)
    return token, expires_at, jti


def create_access_token(
    subject: str,
    *,
    settings: Settings | None = None,
    organization_id: str | None = None,
    roles: tuple[str, ...] = (),
    scopes: tuple[str, ...] = (),
    session_id: str | None = None,
    ttl_seconds: int | None = None,
) -> tuple[str, datetime, str]:
    settings = settings or get_settings()
    return _encode(
        subject,
        "access",
        ttl_seconds or settings.access_token_ttl_seconds,
        settings=settings,
        organization_id=organization_id,
        roles=roles,
        scopes=scopes,
        session_id=session_id,
    )


def create_refresh_token(
    subject: str,
    *,
    settings: Settings | None = None,
    session_id: str | None = None,
    family_id: str | None = None,
) -> tuple[str, datetime, str]:
    settings = settings or get_settings()
    extra = {"fam": family_id} if family_id else None
    return _encode(
        subject,
        "refresh",
        settings.refresh_token_ttl_seconds,
        settings=settings,
        session_id=session_id,
        extra=extra,
    )


def decode_token(
    token: str,
    *,
    expected_type: TokenType | None = None,
    settings: Settings | None = None,
) -> TokenClaims:
    """Validate signature, issuer, audience and expiry, then return claims."""
    settings = settings or get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.secret_key,
            algorithms=[settings.jwt_algorithm],
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "jti"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthenticationError("token expired", code="token_expired") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthenticationError("invalid token", code="token_invalid") from exc

    token_type = payload.get("typ")
    if token_type not in ("access", "refresh"):
        raise AuthenticationError("invalid token type", code="token_invalid")
    if expected_type and token_type != expected_type:
        raise AuthenticationError(
            f"expected a {expected_type} token", code="token_wrong_type"
        )
    scope_value = payload.get("scope", "")
    return TokenClaims(
        subject=payload["sub"],
        token_type=token_type,
        jti=payload["jti"],
        issuer=payload["iss"],
        audience=payload["aud"],
        issued_at=datetime.fromtimestamp(payload["iat"], tz=UTC),
        expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC),
        organization_id=payload.get("org"),
        roles=tuple(payload.get("roles", [])),
        scopes=tuple(scope_value.split()) if scope_value else (),
        session_id=payload.get("sid"),
        raw=payload,
    )


def generate_webhook_secret() -> str:
    return f"whsec_{secrets.token_urlsafe(32)}"


def sign_payload(payload: bytes, secret: str, timestamp: int | None = None) -> str:
    """HMAC-SHA256 signature in the ``t=<ts>,v1=<hex>`` Stripe-like format."""
    ts = timestamp if timestamp is not None else int(datetime.now(UTC).timestamp())
    signed = f"{ts}.".encode() + payload
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def verify_signature(
    payload: bytes,
    signature_header: str,
    secrets_to_try: list[str],
    *,
    tolerance_seconds: int = 300,
    now: datetime | None = None,
) -> bool:
    """Verify a ``t=..,v1=..`` signature header with replay-window checking."""
    if not signature_header:
        return False
    parts: dict[str, str] = {}
    for chunk in signature_header.split(","):
        if "=" not in chunk:
            continue
        key, _, value = chunk.partition("=")
        parts[key.strip()] = value.strip()
    timestamp_raw = parts.get("t")
    provided = parts.get("v1")
    if not timestamp_raw or not provided:
        return False
    try:
        timestamp = int(timestamp_raw)
    except ValueError:
        return False
    reference = (now or datetime.now(UTC)).timestamp()
    if tolerance_seconds > 0 and abs(reference - timestamp) > tolerance_seconds:
        return False
    signed = f"{timestamp}.".encode() + payload
    for secret in secrets_to_try:
        if not secret:
            continue
        expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, provided):
            return True
    return False
