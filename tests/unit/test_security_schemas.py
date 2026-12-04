"""Unit tests for security primitives, schemas and error handling (no database)."""

from __future__ import annotations

import time
import uuid
from decimal import Decimal

import pytest

from ledgercore.config import Settings
from ledgercore.shared.exceptions import (
    AccountingError,
    AuthenticationError,
    ConflictError,
    DomainError,
    NotFoundError,
    ValidationError,
    error_payload,
)
from ledgercore.shared.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    generate_webhook_secret,
    hash_password,
    hash_token,
    needs_rehash,
    sign_payload,
    verify_password,
    verify_signature,
)


@pytest.fixture()
def settings() -> Settings:
    return Settings(
        environment="test",
        secret_key="unit-test-secret-key-at-least-32-chars-long",
        access_token_ttl_seconds=900,
    )


class TestPasswordHashing:
    def test_hash_and_verify(self, settings: Settings) -> None:
        hashed = hash_password("Correct1Horse!", settings)
        assert verify_password("Correct1Horse!", hashed, settings)
        assert not verify_password("Wrong1Horse!", hashed, settings)

    def test_argon2id_parameters(self, settings: Settings) -> None:
        assert hash_password("Correct1Horse!", settings).startswith("$argon2id$")

    def test_needs_rehash_for_plain_text(self, settings: Settings) -> None:
        assert needs_rehash("not-a-hash", settings) is True

    def test_needs_rehash_false_for_current_params(self, settings: Settings) -> None:
        assert needs_rehash(hash_password("Correct1Horse!", settings), settings) is False

    def test_pepper_changes_the_hash(self) -> None:
        plain = Settings(
            environment="test", secret_key="x" * 40, password_pepper=""
        )
        peppered = Settings(
            environment="test", secret_key="x" * 40, password_pepper="pepper-value"
        )
        hashed = hash_password("Correct1Horse!", peppered)
        assert not verify_password("Correct1Horse!", hashed, plain)
        assert verify_password("Correct1Horse!", hashed, peppered)


class TestTokenIssuance:
    def test_access_token_roundtrip(self, settings: Settings) -> None:
        token, expires, jti = create_access_token(
            "user-1", settings=settings, organization_id="org-1", roles=("ADMIN",)
        )
        claims = decode_token(token, expected_type="access", settings=settings)
        assert claims.subject == "user-1"
        assert claims.organization_id == "org-1"
        assert claims.roles == ("ADMIN",)
        assert claims.jti == jti
        assert claims.expires_at == expires

    def test_refresh_token_roundtrip(self, settings: Settings) -> None:
        token, _, _ = create_refresh_token("user-1", settings=settings)
        claims = decode_token(token, expected_type="refresh", settings=settings)
        assert claims.token_type == "refresh"

    def test_expired_token_raises(self, settings: Settings) -> None:
        token, _, _ = create_access_token("user-1", settings=settings, ttl_seconds=-1)
        with pytest.raises(AuthenticationError) as exc:
            decode_token(token, settings=settings)
        assert exc.value.code == "token_expired"

    def test_wrong_type_raises(self, settings: Settings) -> None:
        token, _, _ = create_refresh_token("user-1", settings=settings)
        with pytest.raises(AuthenticationError) as exc:
            decode_token(token, expected_type="access", settings=settings)
        assert exc.value.code == "token_wrong_type"

    def test_tampered_token_raises(self, settings: Settings) -> None:
        token, _, _ = create_access_token("user-1", settings=settings)
        tampered = token[:-4] + "aaaa"
        with pytest.raises(AuthenticationError):
            decode_token(tampered, settings=settings)

    def test_scopes_are_stringified(self, settings: Settings) -> None:
        token, _, _ = create_access_token(
            "user-1", settings=settings, scopes=("account:read", "ledger:read")
        )
        claims = decode_token(token, settings=settings)
        assert set(claims.scopes) == {"account:read", "ledger:read"}

    def test_token_hash_is_stable(self) -> None:
        token = "some-token-value"
        assert hash_token(token) == hash_token(token)
        assert len(hash_token(token)) == 64


class TestWebhookSigning:
    def test_sign_and_verify(self) -> None:
        secret = generate_webhook_secret()
        body = b'{"event":"payment.settled"}'
        signature = sign_payload(body, secret)
        assert verify_signature(body, signature, [secret])

    def test_wrong_secret_fails(self) -> None:
        body = b"{}"
        signature = sign_payload(body, "secret-a")
        assert not verify_signature(body, signature, ["secret-b"])

    def test_tampered_body_fails(self) -> None:
        secret = "shh"
        signature = sign_payload(b'{"a":1}', secret)
        assert not verify_signature(b'{"a":2}', signature, [secret])

    def test_expired_timestamp_fails(self) -> None:
        secret = "shh"
        body = b"{}"
        old = int(time.time()) - 10_000
        signature = sign_payload(body, secret, timestamp=old)
        assert not verify_signature(body, signature, [secret], tolerance_seconds=300)

    def test_multiple_secrets_supported(self) -> None:
        body = b"{}"
        signature = sign_payload(body, "old-secret")
        assert verify_signature(body, signature, ["new-secret", "old-secret"])

    @pytest.mark.parametrize("header", ["", "garbage", "t=notanumber,v1=abc", "v1=abc"])
    def test_malformed_headers_rejected(self, header: str) -> None:
        assert not verify_signature(b"{}", header, ["secret"])

    def test_generated_secret_has_prefix(self) -> None:
        assert generate_webhook_secret().startswith("whsec_")


class TestErrorHierarchy:
    def test_status_codes(self) -> None:
        assert ValidationError().status_code == 422
        assert AuthenticationError().status_code == 401
        assert NotFoundError().status_code == 404
        assert ConflictError().status_code == 409
        assert AccountingError().status_code == 422

    def test_to_dict_includes_details(self) -> None:
        error = DomainError("failed", code="custom", details={"field": "x"})
        payload = error.to_dict()
        assert payload == {"code": "custom", "message": "failed", "details": {"field": "x"}}

    def test_error_payload_envelope(self) -> None:
        payload = error_payload("code", "message", details={"a": 1}, request_id="r-1")
        assert payload["error"]["code"] == "code"
        assert payload["request_id"] == "r-1"


class TestApiSchemas:
    def test_transfer_request_coerces_float_to_decimal(self) -> None:
        from ledgercore.api.schemas import TransferRequest

        request = TransferRequest(
            source_account_id=uuid.uuid4(),
            destination_account_id=uuid.uuid4(),
            amount=1.1,  # type: ignore[arg-type]
            currency="BRL",
        )
        assert isinstance(request.amount, Decimal)
        assert request.amount == Decimal("1.1")

    def test_transfer_request_normalizes_currency(self) -> None:
        from ledgercore.api.schemas import TransferRequest

        request = TransferRequest(
            source_account_id=uuid.uuid4(),
            destination_account_id=uuid.uuid4(),
            amount=Decimal("1.00"),
            currency="brl",
        )
        assert request.currency == "BRL"

    def test_negative_amount_rejected(self) -> None:
        from pydantic import ValidationError as PydanticError

        from ledgercore.api.schemas import TransferRequest

        with pytest.raises(PydanticError):
            TransferRequest(
                source_account_id=uuid.uuid4(),
                destination_account_id=uuid.uuid4(),
                amount=Decimal("-1"),
                currency="BRL",
            )

    def test_balance_response_serializes_decimal_as_string(self) -> None:
        from datetime import UTC, datetime

        from ledgercore.api.schemas import BalanceResponse

        response = BalanceResponse(
            account_id=uuid.uuid4(),
            currency="BRL",
            ledger_balance=Decimal("1234.56"),
            available_balance=Decimal("1000.00"),
            reserved_amount=Decimal("234.56"),
            blocked_amount=Decimal("0"),
            pending_amount=Decimal("0"),
            as_of=datetime.now(UTC),
        )
        dumped = response.model_dump(mode="json")
        assert dumped["ledger_balance"] == "1234.56"
        assert isinstance(dumped["ledger_balance"], str)

    def test_page_meta(self) -> None:
        from ledgercore.shared.schemas import page_meta

        meta = page_meta(total=45, page=2, page_size=20)
        assert meta.pages == 3
        assert meta.has_next is True

    def test_pagination_params_offset(self) -> None:
        from ledgercore.shared.schemas import PaginationParams

        params = PaginationParams(page=3, page_size=10)
        assert params.offset == 20
        assert params.limit == 10


class TestRedaction:
    def test_nested_secrets_are_redacted(self) -> None:
        from ledgercore.shared.observability import redact

        cleaned = redact(
            {
                "user": "alice",
                "password": "secret",
                "nested": {"refresh_token": "abc", "amount": "10.00"},
            }
        )
        assert cleaned["user"] == "alice"
        assert cleaned["password"] == "***REDACTED***"
        assert cleaned["nested"]["refresh_token"] == "***REDACTED***"
        assert cleaned["nested"]["amount"] == "10.00"

    def test_deep_nesting_is_bounded(self) -> None:
        from ledgercore.shared.observability import redact

        deep: dict = {}
        cursor = deep
        for _ in range(12):
            cursor["next"] = {}
            cursor = cursor["next"]
        assert redact(deep) is not None


class TestSettings:
    def test_short_secret_rejected(self) -> None:
        from pydantic import ValidationError as PydanticError

        with pytest.raises(PydanticError):
            Settings(secret_key="short")

    def test_production_requires_stronger_secret(self) -> None:
        from pydantic import ValidationError as PydanticError

        with pytest.raises(PydanticError):
            Settings(environment="production", secret_key="x" * 40, docs_enabled=False)

    def test_invalid_oidc_algorithm_rejected(self) -> None:
        from pydantic import ValidationError as PydanticError

        with pytest.raises(PydanticError):
            Settings(secret_key="x" * 40, oidc_algorithms="HS256")

    def test_functional_currency_default(self, settings: Settings) -> None:
        assert settings.functional_currency == "BRL"
