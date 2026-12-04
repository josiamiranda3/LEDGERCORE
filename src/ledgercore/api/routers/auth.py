"""Authentication endpoints: register, login, refresh, logout, OIDC."""

from __future__ import annotations

from fastapi import APIRouter, Request, status

from ledgercore.api.dependencies import ClientMeta, DbSession, Principal, SettingsDep
from ledgercore.api.schemas import (
    LoginRequest,
    LogoutRequest,
    MeResponse,
    MessageResponse,
    OIDCLoginRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
    UserResponse,
)
from ledgercore.modules.audit.service import AuditService
from ledgercore.modules.identity.service import IdentityService

router = APIRouter(prefix="/auth", tags=["Authentication"])


def _token_response(bundle, settings) -> TokenResponse:
    return TokenResponse(
        access_token=bundle.tokens.access_token,
        refresh_token=bundle.tokens.refresh_token,
        token_type="Bearer",
        expires_in=settings.access_token_ttl_seconds,
        refresh_expires_in=settings.refresh_token_ttl_seconds,
    )


@router.post(
    "/register",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new user",
    description=(
        "Creates a user with an Argon2id password hash and immediately issues a "
        "token pair. The user has no organization yet: create or join one before "
        "calling tenant-scoped endpoints."
    ),
)
def register(
    payload: RegisterRequest,
    session: DbSession,
    settings: SettingsDep,
    client: ClientMeta,
) -> TokenResponse:
    service = IdentityService(session, settings)
    user = service.register(
        email=str(payload.email), password=payload.password, full_name=payload.full_name
    )
    AuditService(session, settings).record(
        action="user.registered",
        resource_type="user",
        resource_id=user.id,
        actor_id=user.id,
        organization_id=None,
        ip_address=client[0],
        user_agent=client[1],
    )
    bundle = service.login(
        email=str(payload.email),
        password=payload.password,
        ip_address=client[0],
        user_agent=client[1],
    )
    session.commit()
    return _token_response(bundle, settings)


@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Authenticate with email and password",
    description=(
        "Returns a JWT access token (short-lived) and a rotating refresh token. "
        "Pass `organization_id` to bind the session to a tenant and receive its "
        "roles and scopes."
    ),
)
def login(
    payload: LoginRequest,
    session: DbSession,
    settings: SettingsDep,
    client: ClientMeta,
) -> TokenResponse:
    service = IdentityService(session, settings)
    bundle = service.login(
        email=str(payload.email),
        password=payload.password,
        ip_address=client[0],
        user_agent=client[1],
        organization_id=payload.organization_id,
    )
    AuditService(session, settings).record(
        action="user.login",
        resource_type="session",
        resource_id=bundle.session.id,
        actor_id=bundle.session.user_id,
        organization_id=payload.organization_id,
        ip_address=client[0],
        user_agent=client[1],
    )
    session.commit()
    return _token_response(bundle, settings)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    summary="Rotate the refresh token",
    description=(
        "Consumes the presented refresh token and issues a new pair. Reusing an "
        "already-rotated token revokes the entire session family (replay defence)."
    ),
)
def refresh(
    payload: RefreshRequest, session: DbSession, settings: SettingsDep, client: ClientMeta
) -> TokenResponse:
    bundle = IdentityService(session, settings).refresh(
        refresh_token=payload.refresh_token, ip_address=client[0]
    )
    session.commit()
    return _token_response(bundle, settings)


@router.post(
    "/logout",
    response_model=MessageResponse,
    summary="Revoke the current session",
    description="Revokes the refresh-token family and denies the presented access token.",
)
def logout(
    payload: LogoutRequest,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: Principal,
) -> MessageResponse:
    service = IdentityService(session, settings)
    service.logout(refresh_token=payload.refresh_token, access_claims=principal.claims)
    AuditService(session, settings).record(
        action="user.logout",
        resource_type="session",
        resource_id=principal.session_id,
        actor_id=principal.user.id,
        organization_id=principal.organization_id,
        outcome="SUCCESS",
    )
    session.commit()
    return MessageResponse(message="session revoked")


@router.post(
    "/oidc",
    response_model=TokenResponse,
    summary="Exchange an OIDC ID token for a LEDGERCORE session",
    description=(
        "Validates an externally issued OIDC ID token (issuer, audience, "
        "signature, expiry) and links or provisions the local user. OAuth2/OIDC "
        "handles authentication only; authorization remains RBAC inside "
        "LEDGERCORE."
    ),
)
def oidc_login(
    payload: OIDCLoginRequest, session: DbSession, settings: SettingsDep, client: ClientMeta
) -> TokenResponse:
    bundle = IdentityService(session, settings).login_with_oidc(
        id_token=payload.id_token, organization_id=payload.organization_id
    )
    session.commit()
    return _token_response(bundle, settings)


@router.get(
    "/me",
    response_model=MeResponse,
    summary="Describe the authenticated principal",
    description="Returns the user, active organization, role and effective permissions.",
)
def me(principal: Principal, session: DbSession, settings: SettingsDep) -> MeResponse:
    return MeResponse(
        user=UserResponse.model_validate(principal.user),
        organization_id=principal.organization_id,
        role=principal.role,
        permissions=sorted(principal.permissions),
    )
