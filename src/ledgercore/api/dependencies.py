"""FastAPI dependencies: authentication, tenancy, permissions and idempotency."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.identity.service import AuthenticatedPrincipal, IdentityService
from ledgercore.shared.database import get_db
from ledgercore.shared.exceptions import AuthenticationError, AuthorizationError

DbSession = Annotated[Session, Depends(get_db)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def _bearer_token(request: Request) -> str:
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthenticationError(
            "missing or malformed Authorization header", code="missing_bearer_token"
        )
    return token.strip()


def get_principal(
    request: Request, session: DbSession, settings: SettingsDep
) -> AuthenticatedPrincipal:
    """Resolve and validate the caller's access token."""
    token = _bearer_token(request)
    principal = IdentityService(session, settings).authenticate_access_token(token)
    request.state.principal = principal
    return principal


Principal = Annotated[AuthenticatedPrincipal, Depends(get_principal)]


def get_organization_id(principal: Principal) -> uuid.UUID:
    """The active tenant for this request.

    Derived from the access token: a caller cannot address another tenant by
    changing a path parameter, because every query is additionally filtered by
    this value.
    """
    if principal.organization_id is None:
        raise AuthorizationError(
            "an organization context is required for this operation",
            code="organization_context_required",
        )
    return principal.organization_id


OrganizationId = Annotated[uuid.UUID, Depends(get_organization_id)]


class RequirePermission:
    """Dependency factory enforcing a single RBAC permission."""

    def __init__(self, permission: str) -> None:
        self.permission = permission

    def __call__(self, principal: Principal) -> AuthenticatedPrincipal:
        if principal.is_platform_admin:
            return principal
        if not principal.has_permission(self.permission):
            raise AuthorizationError(
                f"missing permission: {self.permission}",
                code="permission_denied",
                details={"required": self.permission},
            )
        return principal


def require(permission: str):
    return Depends(RequirePermission(permission))


def get_idempotency_key(
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> str | None:
    """Optional ``Idempotency-Key`` header, validated for length."""
    if idempotency_key is None:
        return None
    key = idempotency_key.strip()
    if not key:
        return None
    if len(key) > 180:
        raise AuthenticationError("Idempotency-Key is too long", code="idempotency_key_too_long")
    return key


IdempotencyKey = Annotated[str | None, Depends(get_idempotency_key)]


def client_meta(request: Request) -> tuple[str | None, str | None]:
    """Best-effort client IP and user agent for auditing."""
    forwarded = request.headers.get("x-forwarded-for")
    ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else None)
    return ip, request.headers.get("user-agent")


ClientMeta = Annotated[tuple, Depends(client_meta)]
