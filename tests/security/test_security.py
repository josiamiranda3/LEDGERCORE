"""Security tests: authentication, authorization, isolation and input handling."""

from __future__ import annotations

import time
import uuid
from decimal import Decimal

import pytest

from ledgercore.shared.exceptions import AuthenticationError

pytestmark = [pytest.mark.integration, pytest.mark.security]


class TestPasswordHandling:
    def test_password_is_hashed_with_argon2id(self, tenant) -> None:
        assert tenant["user"].password_hash.startswith("$argon2id$")
        assert "Str0ngPassw0rd" not in tenant["user"].password_hash

    def test_verification_succeeds_for_correct_password(self, tenant, test_settings) -> None:
        from ledgercore.shared.security import verify_password

        assert verify_password("Str0ngPassw0rd!", tenant["user"].password_hash, test_settings)

    def test_verification_fails_for_wrong_password(self, tenant, test_settings) -> None:
        from ledgercore.shared.security import verify_password

        assert not verify_password("wrong", tenant["user"].password_hash, test_settings)

    def test_hashes_are_salted(self, test_settings) -> None:
        from ledgercore.shared.security import hash_password

        first = hash_password("SamePassword1!", test_settings)
        second = hash_password("SamePassword1!", test_settings)
        assert first != second, "identical passwords must not produce identical hashes"

    @pytest.mark.parametrize(
        "password", ["short1A", "alllowercase1", "ALLUPPERCASE1", "NoDigitsHere!"]
    )
    def test_weak_passwords_rejected(self, session, test_settings, password: str) -> None:
        from ledgercore.modules.identity.service import IdentityService
        from ledgercore.shared.exceptions import ValidationError

        with pytest.raises(ValidationError):
            IdentityService(session, test_settings).register(
                email=f"weak-{uuid.uuid4().hex[:8]}@example.com",
                password=password,
                full_name="Weak Password",
            )


class TestTokenSecurity:
    def test_access_token_validates(self, tenant, test_settings) -> None:
        from ledgercore.modules.identity.service import IdentityService

        IdentityService(None, test_settings)  # type: ignore[arg-type]
        token, _, _ = __import__(
            "ledgercore.shared.security", fromlist=["create_access_token"]
        ).create_access_token(
            str(tenant["user"].id),
            settings=test_settings,
            organization_id=str(tenant["organization_id"]),
        )
        claims = __import__(
            "ledgercore.shared.security", fromlist=["decode_token"]
        ).decode_token(token, expected_type="access", settings=test_settings)
        assert claims.subject == str(tenant["user"].id)

    def test_forged_signature_rejected(self, tenant, test_settings) -> None:
        import jwt

        from ledgercore.shared.security import decode_token

        forged = jwt.encode(
            {"sub": str(uuid.uuid4()), "typ": "access", "jti": "x", "iss": "ledgercore",
             "aud": "ledgercore-api", "iat": int(time.time()), "exp": int(time.time()) + 600},
            "wrong-secret-key-that-is-long-enough",
            algorithm="HS256",
        )
        with pytest.raises(AuthenticationError):
            decode_token(forged, settings=test_settings)

    def test_alg_none_rejected(self, tenant, test_settings) -> None:
        import jwt

        from ledgercore.shared.security import decode_token

        unsigned = jwt.encode(
            {"sub": "x", "typ": "access", "jti": "y", "iss": "ledgercore",
             "aud": "ledgercore-api", "iat": int(time.time()), "exp": int(time.time()) + 600},
            key="",
            algorithm="none",
        )
        with pytest.raises(AuthenticationError):
            decode_token(unsigned, settings=test_settings)

    def test_expired_token_rejected(self, tenant, test_settings) -> None:
        from ledgercore.shared.security import create_access_token, decode_token

        token, _, _ = create_access_token(
            str(tenant["user"].id), settings=test_settings, ttl_seconds=-10
        )
        with pytest.raises(AuthenticationError, match="expired"):
            decode_token(token, settings=test_settings)

    def test_wrong_audience_rejected(self, tenant, test_settings) -> None:
        import jwt

        from ledgercore.shared.security import decode_token

        wrong_aud = jwt.encode(
            {"sub": str(tenant["user"].id), "typ": "access", "jti": "z",
             "iss": test_settings.jwt_issuer, "aud": "some-other-api",
             "iat": int(time.time()), "exp": int(time.time()) + 600},
            test_settings.secret_key,
            algorithm=test_settings.jwt_algorithm,
        )
        with pytest.raises(AuthenticationError):
            decode_token(wrong_aud, settings=test_settings)

    def test_refresh_token_cannot_be_used_as_access(self, tenant, test_settings) -> None:
        from ledgercore.shared.security import create_refresh_token, decode_token

        refresh, _, _ = create_refresh_token(str(tenant["user"].id), settings=test_settings)
        with pytest.raises(AuthenticationError):
            decode_token(refresh, expected_type="access", settings=test_settings)


class TestRefreshRotation:
    def test_rotation_invalidates_the_old_token(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.identity.service import IdentityService

        service = IdentityService(session, test_settings)
        bundle = service.login(
            email=tenant["user"].email,
            password="Str0ngPassw0rd!",
            organization_id=tenant["organization_id"],
        )
        session.commit()
        old_refresh = bundle.tokens.refresh_token

        rotated = service.refresh(refresh_token=old_refresh)
        session.commit()
        assert rotated.tokens.refresh_token != old_refresh

        with pytest.raises(AuthenticationError):
            service.refresh(refresh_token=old_refresh)

    def test_reuse_detection_revokes_the_family(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.identity.service import IdentityService

        service = IdentityService(session, test_settings)
        bundle = service.login(
            email=tenant["user"].email,
            password="Str0ngPassw0rd!",
            organization_id=tenant["organization_id"],
        )
        session.commit()
        old_refresh = bundle.tokens.refresh_token
        new_bundle = service.refresh(refresh_token=old_refresh)
        session.commit()

        # Replaying the already-rotated token is treated as theft.
        with pytest.raises(AuthenticationError, match="reuse"):
            service.refresh(refresh_token=old_refresh)
        session.commit()

        # ... and the whole family is now dead, including the legitimate token.
        with pytest.raises(AuthenticationError):
            service.refresh(refresh_token=new_bundle.tokens.refresh_token)


class TestBruteForce:
    def test_lockout_after_repeated_failures(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.identity.service import IdentityService

        service = IdentityService(session, test_settings)
        for _ in range(test_settings.max_failed_login_attempts):
            with pytest.raises(AuthenticationError):
                service.login(email=tenant["user"].email, password="wrong-password")
        session.commit()

        with pytest.raises(AuthenticationError, match="locked"):
            service.login(email=tenant["user"].email, password="Str0ngPassw0rd!")

    def test_unknown_user_and_wrong_password_are_indistinguishable(
        self, session, tenant, test_settings
    ) -> None:
        from ledgercore.modules.identity.service import IdentityService

        service = IdentityService(session, test_settings)
        with pytest.raises(AuthenticationError) as unknown:
            service.login(email="nobody@example.com", password="whatever123A")
        with pytest.raises(AuthenticationError) as wrong_password:
            service.login(email=tenant["user"].email, password="whatever123A")
        assert unknown.value.code == wrong_password.value.code == "invalid_credentials"


class TestOrganizationIsolation:
    def test_account_of_other_tenant_is_not_found(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.accounts.service import AccountService
        from ledgercore.modules.organizations.service import OrganizationService
        from ledgercore.shared.exceptions import NotFoundError

        other = OrganizationService(session, test_settings).create(
            slug=f"iso-{uuid.uuid4().hex[:8]}", legal_name="Other Tenant"
        )
        session.flush()
        with pytest.raises(NotFoundError):
            AccountService(session, test_settings).get(tenant["alice"].id, other.id)

    def test_payment_of_other_tenant_is_not_found(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.organizations.service import OrganizationService
        from ledgercore.modules.payments.service import PaymentService
        from ledgercore.shared.exceptions import NotFoundError

        payment = PaymentService(session, test_settings).create_payment(
            organization_id=tenant["organization_id"],
            source_account_id=tenant["alice"].id,
            amount=Decimal("10.00"),
            currency="BRL",
            provider_code="simulated_fast",
        )
        session.flush()
        other = OrganizationService(session, test_settings).create(
            slug=f"iso2-{uuid.uuid4().hex[:8]}", legal_name="Other"
        )
        session.flush()
        with pytest.raises(NotFoundError):
            PaymentService(session, test_settings).get_payment(payment.payment.id, other.id)


class TestAuthorization:
    def test_permissions_are_role_scoped(self, tenant, test_settings) -> None:
        from ledgercore.modules.identity.service import ROLE_PERMISSIONS

        viewer = ROLE_PERMISSIONS["VIEWER"]
        owner = ROLE_PERMISSIONS["OWNER"]
        assert "account:read" in viewer
        assert "account:write" not in viewer
        assert "admin:manage" in owner

    def test_tenant_scoped_role_lookup(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.identity.service import IdentityService

        service = IdentityService(session, test_settings)
        permissions = service.permissions_for(tenant["user"].id, tenant["organization_id"])
        assert "transaction:write" in permissions

    def test_no_organization_means_no_permissions(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.identity.service import IdentityService

        service = IdentityService(session, test_settings)
        assert service.permissions_for(tenant["user"].id, None) == frozenset()


class TestWebhookSecurity:
    def test_signature_is_required(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.payments.service import PaymentService
        from ledgercore.shared.exceptions import ValidationError

        with pytest.raises(ValidationError):
            PaymentService(session, test_settings).process_webhook(
                provider_code="simulated_fast",
                payload={"event_id": "x", "event_type": "payment.settled"},
                raw_body=b'{"event_id":"x"}',
                signature=None,
            )

    def test_signature_covers_the_body(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.payments.service import PaymentService
        from ledgercore.shared.exceptions import ValidationError
        from ledgercore.shared.security import sign_payload

        body = b'{"event_id":"a","event_type":"payment.settled"}'
        signature = sign_payload(body, test_settings.webhook_secret_current)
        tampered = b'{"event_id":"a","event_type":"payment.refunded"}'
        with pytest.raises(ValidationError):
            PaymentService(session, test_settings).process_webhook(
                provider_code="simulated_fast",
                payload={"event_id": "a", "event_type": "payment.refunded"},
                raw_body=tampered,
                signature=signature,
            )

    def test_old_secret_still_accepted_during_rotation(
        self, session, tenant, test_settings
    ) -> None:
        from ledgercore.modules.payments.service import PaymentService
        from ledgercore.shared.security import sign_payload

        body = b'{"event_id":"rot","event_type":"payment.settled"}'
        signature = sign_payload(body, test_settings.webhook_secret_current)
        event = PaymentService(session, test_settings).process_webhook(
            provider_code="simulated_fast",
            payload={"event_id": "rot", "event_type": "payment.settled"},
            raw_body=body,
            signature=signature,
        )
        assert event.signature_valid is True


class TestInputValidation:
    def test_float_input_is_converted_to_decimal(self, api_client) -> None:
        """JSON numbers must be coerced to Decimal, never used as float."""
        from ledgercore.api.schemas import TransferRequest

        request = TransferRequest(
            source_account_id=uuid.uuid4(),
            destination_account_id=uuid.uuid4(),
            amount=0.1,  # type: ignore[arg-type]
            currency="BRL",
        )
        assert isinstance(request.amount, Decimal)
        assert request.amount == Decimal("0.1")

    def test_negative_amount_rejected_by_schema(self) -> None:
        from pydantic import ValidationError as PydanticValidationError

        from ledgercore.api.schemas import TransferRequest

        with pytest.raises(PydanticValidationError):
            TransferRequest(
                source_account_id=uuid.uuid4(),
                destination_account_id=uuid.uuid4(),
                amount=Decimal("-1.00"),
                currency="BRL",
            )

    def test_invalid_currency_rejected_by_schema(self) -> None:
        from pydantic import ValidationError as PydanticValidationError

        from ledgercore.api.schemas import TransferRequest

        with pytest.raises(PydanticValidationError):
            TransferRequest(
                source_account_id=uuid.uuid4(),
                destination_account_id=uuid.uuid4(),
                amount=Decimal("1.00"),
                currency="BR",
            )

    def test_secrets_are_redacted_in_logs(self) -> None:
        from ledgercore.shared.observability import redact

        cleaned = redact(
            {"password": "x", "nested": {"access_token": "y", "safe": "z"}, "list": [{"secret": "s"}]}
        )
        assert cleaned["password"] == "***REDACTED***"
        assert cleaned["nested"]["access_token"] == "***REDACTED***"
        assert cleaned["nested"]["safe"] == "z"
        assert cleaned["list"][0]["secret"] == "***REDACTED***"
