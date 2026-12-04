"""Domain error hierarchy and the canonical HTTP error envelope."""

from __future__ import annotations

from typing import Any

__all__ = [
    "AccountingError",
    "AuthenticationError",
    "AuthorizationError",
    "ConflictError",
    "DomainError",
    "IdempotencyConflictError",
    "InsufficientFundsError",
    "InvalidStateTransitionError",
    "LimitExceededError",
    "NotFoundError",
    "ProviderError",
    "RateLimitedError",
    "ReconciliationError",
    "RiskBlockedError",
    "ValidationError",
    "error_payload",
]


class DomainError(Exception):
    """Base class for all business-level failures.

    ``code`` is a stable, machine-readable identifier; ``status_code`` maps to
    the HTTP response; ``details`` carries structured context that is safe to
    expose (never secrets or PII).
    """

    code: str = "domain_error"
    status_code: int = 400
    message: str = "A domain rule rejected the request"

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        details: dict[str, Any] | None = None,
        status_code: int | None = None,
    ) -> None:
        self.message = message or self.message
        self.code = code or self.code
        self.details = details or {}
        if status_code is not None:
            self.status_code = status_code
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class ValidationError(DomainError):
    code = "validation_error"
    status_code = 422
    message = "Request payload failed validation"


class AuthenticationError(DomainError):
    code = "authentication_failed"
    status_code = 401
    message = "Authentication credentials are missing or invalid"


class AuthorizationError(DomainError):
    code = "authorization_failed"
    status_code = 403
    message = "The authenticated principal is not allowed to perform this action"


class NotFoundError(DomainError):
    code = "not_found"
    status_code = 404
    message = "The requested resource does not exist"


class ConflictError(DomainError):
    code = "conflict"
    status_code = 409
    message = "The request conflicts with the current state of the resource"


class InvalidStateTransitionError(ConflictError):
    code = "invalid_state_transition"
    message = "The requested state transition is not allowed"


class IdempotencyConflictError(ConflictError):
    code = "idempotency_key_reused"
    message = "The idempotency key was already used with a different request payload"


class InsufficientFundsError(DomainError):
    code = "insufficient_funds"
    status_code = 422
    message = "The account does not have enough available balance"


class LimitExceededError(DomainError):
    code = "limit_exceeded"
    status_code = 422
    message = "A configured limit would be exceeded by this operation"


class AccountingError(DomainError):
    code = "accounting_error"
    status_code = 422
    message = "The accounting rule rejected this journal"


class RiskBlockedError(DomainError):
    code = "risk_blocked"
    status_code = 422
    message = "The transaction was blocked by the risk engine"


class ProviderError(DomainError):
    code = "provider_error"
    status_code = 502
    message = "The payment provider failed to process the request"


class ReconciliationError(DomainError):
    code = "reconciliation_error"
    status_code = 422
    message = "The reconciliation run could not be completed"


class RateLimitedError(DomainError):
    code = "rate_limited"
    status_code = 429
    message = "Too many requests; retry later"


def error_payload(
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Canonical error envelope shared by every endpoint."""
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = details
    payload: dict[str, Any] = {"error": error}
    if request_id:
        payload["request_id"] = request_id
    return payload
