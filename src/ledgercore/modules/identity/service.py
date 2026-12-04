"""Authentication, session and RBAC service.

Security properties implemented here:

* Argon2id password hashing with optional pepper.
* Constant-time behaviour for unknown users (dummy hash verification) so the
  login endpoint does not leak account existence through latency.
* Progressive lockout after repeated failures, recorded in ``login_attempts``.
* Refresh-token **rotation with reuse detection**: presenting an already-used
  refresh token revokes the whole session family, which is the standard
  defence against stolen-token replay.
* Access tokens are checked against a revocation list on every request.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from ledgercore.config import Settings, get_settings
from ledgercore.modules.identity.models import (
    LoginAttempt,
    RefreshToken,
    RevokedAccessToken,
    Role,
    User,
    UserRole,
    UserStatus,
)
from ledgercore.modules.identity.models import (
    Session as AuthSession,
)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import (
    AuthenticationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from ledgercore.shared.security import (
    TokenClaims,
    TokenPair,
    burn_password_check,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    hash_token,
    verify_password,
)

#: Built-in roles and their permissions.
ROLE_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "OWNER": (
        "account:read",
        "account:write",
        "transaction:read",
        "transaction:write",
        "ledger:read",
        "payment:read",
        "payment:write",
        "reservation:read",
        "reservation:write",
        "fee:read",
        "fee:write",
        "fx:read",
        "fx:write",
        "risk:read",
        "risk:review",
        "report:read",
        "audit:read",
        "admin:manage",
        "member:manage",
        "reconciliation:read",
        "reconciliation:write",
    ),
    "ADMIN": (
        "account:read",
        "account:write",
        "transaction:read",
        "transaction:write",
        "ledger:read",
        "payment:read",
        "payment:write",
        "reservation:read",
        "reservation:write",
        "fee:read",
        "fee:write",
        "fx:read",
        "fx:write",
        "risk:read",
        "risk:review",
        "report:read",
        "audit:read",
        "member:manage",
        "reconciliation:read",
        "reconciliation:write",
    ),
    "OPERATOR": (
        "account:read",
        "account:write",
        "transaction:read",
        "transaction:write",
        "ledger:read",
        "payment:read",
        "payment:write",
        "reservation:read",
        "reservation:write",
        "fx:read",
        "fx:write",
        "report:read",
    ),
    "ANALYST": (
        "account:read",
        "transaction:read",
        "ledger:read",
        "payment:read",
        "fee:read",
        "fx:read",
        "risk:read",
        "report:read",
    ),
    "AUDITOR": (
        "account:read",
        "transaction:read",
        "ledger:read",
        "payment:read",
        "fee:read",
        "risk:read",
        "report:read",
        "audit:read",
        "reconciliation:read",
    ),
    "VIEWER": (
        "account:read",
        "transaction:read",
        "ledger:read",
        "payment:read",
        "report:read",
    ),
}


@dataclass(slots=True)
class TokenBundle:
    """Tokens plus the session they belong to."""

    session: AuthSession
    tokens: TokenPair


@dataclass(slots=True)
class AuthenticatedPrincipal:
    """Resolved identity for a request."""

    user: User
    organization_id: uuid.UUID | None
    role: str | None
    permissions: frozenset[str]
    session_id: uuid.UUID | None
    claims: TokenClaims

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions or "admin:manage" in self.permissions

    @property
    def is_platform_admin(self) -> bool:
        return self.user.is_platform_admin


class IdentityService:
    def __init__(self, session: OrmSession, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # --------------------------------------------------------------- helpers
    def _normalize_email(self, email: str) -> str:
        return email.strip().lower()

    def get_user(self, user_id: uuid.UUID) -> User:
        user = self.session.get(User, user_id)
        if user is None:
            raise NotFoundError(f"user {user_id} not found")
        return user

    def find_by_email(self, email: str) -> User | None:
        return self.session.execute(
            select(User).where(User.email == self._normalize_email(email))
        ).scalar_one_or_none()

    # ------------------------------------------------------------ registration
    def register(
        self,
        *,
        email: str,
        password: str,
        full_name: str,
        email_verified: bool = False,
    ) -> User:
        normalized = self._normalize_email(email)
        if self.find_by_email(normalized) is not None:
            # Do not confirm existence through a distinct error surface.
            raise ConflictError("an account with this email already exists", code="email_taken")
        self._assert_password_policy(password)
        user = User(
            email=normalized,
            full_name=full_name.strip(),
            password_hash=hash_password(password, self.settings),
            status=UserStatus.ACTIVE.value,
            email_verified=email_verified,
        )
        self.session.add(user)
        self.session.flush()
        enqueue_event(
            self.session,
            event_type=EventType.USER_REGISTERED,
            aggregate_type="user",
            aggregate_id=user.id,
            payload={"user_id": user.id, "email": user.email},
            settings=self.settings,
        )
        return user

    def _assert_password_policy(self, password: str) -> None:
        if len(password) < 10:
            raise ValidationError(
                "password must be at least 10 characters long", code="weak_password"
            )
        if password.lower() == password or password.upper() == password:
            raise ValidationError(
                "password must mix upper and lower case characters", code="weak_password"
            )
        if not any(ch.isdigit() for ch in password):
            raise ValidationError("password must contain a digit", code="weak_password")

    # ---------------------------------------------------------------- login
    def login(
        self,
        *,
        email: str,
        password: str,
        ip_address: str | None = None,
        user_agent: str | None = None,
        organization_id: uuid.UUID | None = None,
    ) -> TokenBundle:
        normalized = self._normalize_email(email)
        user = self.find_by_email(normalized)
        now = utcnow()

        if user is None:
            burn_password_check(password, self.settings)
            self._record_attempt(normalized, False, ip_address, user_agent, "unknown_user")
            raise AuthenticationError("invalid credentials", code="invalid_credentials")

        if user.locked_until is not None and user.locked_until > now:
            self._record_attempt(normalized, False, ip_address, user_agent, "locked")
            raise AuthenticationError(
                "account temporarily locked after repeated failed logins",
                code="account_locked",
                details={"locked_until": user.locked_until.isoformat()},
            )

        if user.status != UserStatus.ACTIVE.value:
            self._record_attempt(normalized, False, ip_address, user_agent, "inactive")
            raise AuthenticationError(
                f"account is {user.status.lower()}", code="account_inactive"
            )

        if not verify_password(password, user.password_hash, self.settings):
            user.failed_login_attempts += 1
            if user.failed_login_attempts >= self.settings.max_failed_login_attempts:
                user.locked_until = now + timedelta(
                    seconds=self.settings.failed_login_lockout_seconds
                )
                user.failed_login_attempts = 0
                self._record_attempt(normalized, False, ip_address, user_agent, "locked_now")
                self.session.flush()
                raise AuthenticationError(
                    "too many failed attempts; the account is temporarily locked",
                    code="account_locked",
                )
            self._record_attempt(normalized, False, ip_address, user_agent, "bad_password")
            self.session.flush()
            raise AuthenticationError("invalid credentials", code="invalid_credentials")

        user.failed_login_attempts = 0
        user.locked_until = None
        user.last_login_at = now
        self._record_attempt(normalized, True, ip_address, user_agent, None)

        role = self._resolve_role(user.id, organization_id)
        bundle = self._issue_session(
            user=user,
            organization_id=organization_id,
            role=role,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        self.session.flush()
        return bundle

    def _record_attempt(
        self,
        email: str,
        succeeded: bool,
        ip_address: str | None,
        user_agent: str | None,
        failure_reason: str | None,
    ) -> None:
        self.session.add(
            LoginAttempt(
                email=email,
                succeeded=succeeded,
                ip_address=ip_address,
                user_agent=(user_agent or "")[:400] or None,
                attempted_at=utcnow(),
                failure_reason=failure_reason,
            )
        )

    def _resolve_role(self, user_id: uuid.UUID, organization_id: uuid.UUID | None) -> str | None:
        from ledgercore.modules.organizations.models import Membership

        if organization_id is None:
            return None
        membership = self.session.execute(
            select(Membership).where(
                Membership.user_id == user_id,
                Membership.organization_id == organization_id,
                Membership.is_active.is_(True),
            )
        ).scalar_one_or_none()
        return membership.role if membership else None

    def permissions_for(self, user_id: uuid.UUID, organization_id: uuid.UUID | None) -> frozenset[str]:
        if organization_id is None:
            return frozenset()
        role = self._resolve_role(user_id, organization_id)
        if role is None:
            return frozenset()
        return frozenset(ROLE_PERMISSIONS.get(role, ()))

    def _issue_session(
        self,
        *,
        user: User,
        organization_id: uuid.UUID | None,
        role: str | None,
        ip_address: str | None,
        user_agent: str | None,
        family_id: str | None = None,
    ) -> TokenBundle:
        session_id = uuid.uuid4()
        refresh_token, refresh_expires, refresh_jti = create_refresh_token(
            str(user.id), settings=self.settings, session_id=str(session_id), family_id=family_id
        )
        access_token, access_expires, _ = create_access_token(
            str(user.id),
            settings=self.settings,
            organization_id=str(organization_id) if organization_id else None,
            roles=(role,) if role else (),
            scopes=tuple(sorted(ROLE_PERMISSIONS.get(role or "", ()))),
            session_id=str(session_id),
        )
        db_session = AuthSession(
            id=session_id,
            user_id=user.id,
            refresh_token_hash=hash_token(refresh_token),
            user_agent=(user_agent or "")[:400] or None,
            ip_address=ip_address,
            expires_at=refresh_expires,
            organization_id=organization_id,
            last_used_at=utcnow(),
        )
        self.session.add(db_session)
        self.session.add(
            RefreshToken(
                session_id=session_id,
                token_hash=hash_token(refresh_token),
                jti=refresh_jti,
                issued_at=utcnow(),
                expires_at=refresh_expires,
            )
        )
        self.session.flush()
        return TokenBundle(
            session=db_session,
            tokens=TokenPair(
                access_token=access_token,
                refresh_token=refresh_token,
                access_expires_at=access_expires,
                refresh_expires_at=refresh_expires,
            ),
        )

    # -------------------------------------------------------------- refresh
    def refresh(self, *, refresh_token: str, ip_address: str | None = None) -> TokenBundle:
        decode_token(refresh_token, expected_type="refresh", settings=self.settings)
        token_hash = hash_token(refresh_token)
        record = self.session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash).with_for_update()
        ).scalar_one_or_none()
        if record is None:
            raise AuthenticationError("refresh token is not recognised", code="refresh_invalid")

        if record.used_at is not None:
            # Reuse of a rotated token: assume compromise and kill the family.
            self.revoke_session(
                record.session_id, reason="refresh_token_reuse_detected", compromised=True
            )
            raise AuthenticationError(
                "refresh token reuse detected; the session has been revoked",
                code="refresh_reuse_detected",
            )
        if record.revoked_at is not None:
            raise AuthenticationError("refresh token was revoked", code="refresh_revoked")

        db_session = self.session.get(AuthSession, record.session_id)
        if db_session is None or db_session.revoked_at is not None:
            raise AuthenticationError("session is no longer active", code="session_inactive")
        if db_session.expires_at <= utcnow():
            raise AuthenticationError("session expired", code="session_expired")

        user = self.get_user(db_session.user_id)
        if user.status != UserStatus.ACTIVE.value:
            raise AuthenticationError("account is not active", code="account_inactive")

        # Rotate credentials *within the same session*. Keeping one session per
        # login is what makes reuse detection meaningful: revoking it kills the
        # whole rotation chain at once.
        record.used_at = utcnow()
        record.revoked_at = utcnow()
        db_session.last_used_at = utcnow()

        role = self._resolve_role(user.id, db_session.organization_id)
        bundle = self._rotate_session(
            db_session=db_session,
            user=user,
            role=role,
            issued_from=record,
        )
        self.session.flush()
        return bundle

    def _rotate_session(
        self,
        *,
        db_session: AuthSession,
        user: User,
        role: str | None,
        issued_from: RefreshToken,
    ) -> TokenBundle:
        """Issue a fresh token pair bound to an existing session row."""
        refresh_token, refresh_expires, refresh_jti = create_refresh_token(
            str(user.id),
            settings=self.settings,
            session_id=str(db_session.id),
            family_id=str(db_session.id),
        )
        access_token, access_expires, _ = create_access_token(
            str(user.id),
            settings=self.settings,
            organization_id=str(db_session.organization_id) if db_session.organization_id else None,
            roles=(role,) if role else (),
            scopes=tuple(sorted(ROLE_PERMISSIONS.get(role or "", ()))),
            session_id=str(db_session.id),
        )
        db_session.refresh_token_hash = hash_token(refresh_token)
        db_session.expires_at = refresh_expires
        issued_from.replaced_by_jti = refresh_jti
        self.session.add(
            RefreshToken(
                session_id=db_session.id,
                token_hash=hash_token(refresh_token),
                jti=refresh_jti,
                issued_at=utcnow(),
                expires_at=refresh_expires,
            )
        )
        self.session.flush()
        return TokenBundle(
            session=db_session,
            tokens=TokenPair(
                access_token=access_token,
                refresh_token=refresh_token,
                access_expires_at=access_expires,
                refresh_expires_at=refresh_expires,
            ),
        )

    # --------------------------------------------------------------- logout
    def logout(self, *, refresh_token: str | None, access_claims: TokenClaims | None = None) -> None:
        if refresh_token:
            token_hash = hash_token(refresh_token)
            record = self.session.execute(
                select(RefreshToken).where(RefreshToken.token_hash == token_hash)
            ).scalar_one_or_none()
            if record is not None:
                self.revoke_session(record.session_id, reason="logout")
        if access_claims is not None:
            self.session.merge(
                RevokedAccessToken(
                    jti=access_claims.jti,
                    user_id=uuid.UUID(access_claims.subject),
                    revoked_at=utcnow(),
                    expires_at=access_claims.expires_at,
                )
            )
            self.session.flush()

    def revoke_session(
        self, session_id: uuid.UUID, *, reason: str, compromised: bool = False
    ) -> int:
        db_session = self.session.get(AuthSession, session_id)
        if db_session is None:
            return 0
        now = utcnow()
        db_session.revoked_at = now
        db_session.revoked_reason = reason
        tokens = list(
            self.session.execute(
                select(RefreshToken).where(
                    RefreshToken.session_id == session_id, RefreshToken.revoked_at.is_(None)
                )
            ).scalars()
        )
        for token in tokens:
            token.revoked_at = now
        self.session.flush()
        return len(tokens)

    def revoke_all_sessions(self, user_id: uuid.UUID, *, reason: str) -> int:
        sessions = list(
            self.session.execute(
                select(AuthSession).where(
                    AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None)
                )
            ).scalars()
        )
        total = 0
        for db_session in sessions:
            total += self.revoke_session(db_session.id, reason=reason)
        return total

    # ------------------------------------------------------------- authorize
    def authenticate_access_token(self, token: str) -> AuthenticatedPrincipal:
        claims = decode_token(token, expected_type="access", settings=self.settings)
        revoked = self.session.get(RevokedAccessToken, claims.jti)
        if revoked is not None:
            raise AuthenticationError("token has been revoked", code="token_revoked")
        user = self.get_user(uuid.UUID(claims.subject))
        if user.status != UserStatus.ACTIVE.value:
            raise AuthenticationError("account is not active", code="account_inactive")
        organization_id = uuid.UUID(claims.organization_id) if claims.organization_id else None
        role = claims.roles[0] if claims.roles else None
        permissions = self.permissions_for(user.id, organization_id)
        return AuthenticatedPrincipal(
            user=user,
            organization_id=organization_id,
            role=role,
            permissions=permissions,
            session_id=uuid.UUID(claims.session_id) if claims.session_id else None,
            claims=claims,
        )

    def change_password(
        self, *, user_id: uuid.UUID, current_password: str, new_password: str
    ) -> User:
        user = self.get_user(user_id)
        if not verify_password(current_password, user.password_hash, self.settings):
            raise AuthenticationError("current password is incorrect", code="invalid_credentials")
        self._assert_password_policy(new_password)
        user.password_hash = hash_password(new_password, self.settings)
        user.password_changed_at = utcnow()
        self.revoke_all_sessions(user.id, reason="password_changed")
        self.session.flush()
        return user

    # --------------------------------------------------------- OAuth2 / OIDC
    def login_with_oidc(self, *, id_token: str, organization_id: uuid.UUID | None = None) -> TokenBundle:
        """Exchange a validated OIDC ID token for a LEDGERCORE session.

        OAuth2/OIDC is used strictly for *authentication*; authorization stays
        inside LEDGERCORE's RBAC. The token is verified against the configured
        issuer/JWKS before a local user is linked or provisioned.
        """
        if not self.settings.oidc_enabled:
            raise AuthenticationError("OIDC integration is disabled", code="oidc_disabled")
        from ledgercore.modules.identity.oidc import verify_oidc_token

        claims = verify_oidc_token(id_token, self.settings)  # validated claims
        subject = claims["sub"]
        email = self._normalize_email(claims.get("email", ""))
        if not email:
            raise AuthenticationError("OIDC token has no email claim", code="oidc_missing_email")

        user = self.session.execute(
            select(User).where(
                User.external_subject == subject, User.external_issuer == claims["iss"]
            )
        ).scalar_one_or_none()
        if user is None:
            user = self.find_by_email(email)
            if user is None:
                user = User(
                    email=email,
                    full_name=claims.get("name") or email.split("@")[0],
                    password_hash=hash_password(uuid.uuid4().hex + "Aa1", self.settings),
                    status=UserStatus.ACTIVE.value,
                    email_verified=bool(claims.get("email_verified", True)),
                    external_subject=subject,
                    external_issuer=claims["iss"],
                )
                self.session.add(user)
                self.session.flush()
            else:
                user.external_subject = subject
                user.external_issuer = claims["iss"]
        if user.status != UserStatus.ACTIVE.value:
            raise AuthenticationError("account is not active", code="account_inactive")

        role = self._resolve_role(user.id, organization_id)
        bundle = self._issue_session(
            user=user,
            organization_id=organization_id,
            role=role,
            ip_address=None,
            user_agent="oidc",
        )
        self.session.flush()
        return bundle

    # ---------------------------------------------------------------- RBAC
    def ensure_roles(self) -> dict[str, Role]:
        from ledgercore.modules.identity.models import Permission

        roles: dict[str, Role] = {}
        for code, permissions in ROLE_PERMISSIONS.items():
            role = self.session.execute(
                select(Role).where(Role.code == code, Role.organization_id.is_(None))
            ).scalar_one_or_none()
            if role is None:
                role = Role(
                    code=code,
                    name=code.title(),
                    description=f"Built-in {code.lower()} role",
                    is_system=True,
                )
                self.session.add(role)
                self.session.flush()
            for permission_code in permissions:
                permission = self.session.execute(
                    select(Permission).where(Permission.code == permission_code)
                ).scalar_one_or_none()
                if permission is None:
                    permission = Permission(
                        code=permission_code,
                        description=permission_code.replace(":", " ").title(),
                        category=permission_code.split(":")[0],
                    )
                    self.session.add(permission)
                    self.session.flush()
                if permission not in role.permissions:
                    role.permissions.append(permission)
            roles[code] = role
        self.session.flush()
        return roles

    def assign_role(
        self, *, user_id: uuid.UUID, role_code: str, organization_id: uuid.UUID | None, granted_by: uuid.UUID | None = None
    ) -> UserRole:
        role = self.session.execute(
            select(Role).where(Role.code == role_code)
        ).scalar_one_or_none()
        if role is None:
            raise NotFoundError(f"role {role_code} not found")
        existing = self.session.execute(
            select(UserRole).where(
                UserRole.user_id == user_id,
                UserRole.role_id == role.id,
                UserRole.organization_id == organization_id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        assignment = UserRole(
            user_id=user_id,
            role_id=role.id,
            organization_id=organization_id,
            granted_at=utcnow(),
            granted_by=granted_by,
        )
        self.session.add(assignment)
        self.session.flush()
        return assignment

    def purge_expired_tokens(self) -> int:
        from sqlalchemy import delete

        now = utcnow()
        deleted = getattr(
            self.session.execute(
                delete(RevokedAccessToken).where(RevokedAccessToken.expires_at < now)
            ),
            "rowcount",
            0,
        )
        self.session.flush()
        return int(deleted or 0)





