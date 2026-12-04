"""Request/response schemas for the v1 API."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_serializer, field_validator

from ledgercore.shared.money import normalize_currency

# Re-exported for the routers: endpoint code has a single schema import, and
# these names must stay importable from here even though they are defined in
# ``shared.schemas`` (see __all__ below, which marks them as public API).
from ledgercore.shared.schemas import (
    APIModel,
    ErrorDetail,
    ErrorResponse,
    MessageResponse,
    PageMeta,
    PageResponse,
    PaginationParams,
    page_meta,
)

__all__ = [
    "APIModel",
    "ErrorDetail",
    "ErrorResponse",
    "MessageResponse",
    "PageMeta",
    "PageResponse",
    "PaginationParams",
    "page_meta",
]

CURRENCY_PATTERN = r"^[A-Za-z]{3}$"


def _to_decimal(value: Any) -> Any:
    if isinstance(value, float):
        # Accept JSON numbers but immediately convert to Decimal so no float
        # arithmetic ever happens downstream.
        return Decimal(str(value))
    if isinstance(value, int):
        return Decimal(value)
    return value


class DecimalIn(BaseModel):
    """Mixin that coerces numeric inputs to Decimal and rejects NaN/Inf."""

    model_config = ConfigDict(str_strip_whitespace=True)

    @field_validator("*", mode="before")
    @classmethod
    def _coerce(cls, value: Any) -> Any:
        return _to_decimal(value)


# --------------------------------------------------------------------- auth
class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=10, max_length=128)
    full_name: str = Field(min_length=2, max_length=200)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)
    organization_id: uuid.UUID | None = None


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=10)


class LogoutRequest(BaseModel):
    refresh_token: str | None = None


class TokenResponse(APIModel):
    access_token: str
    refresh_token: str
    token_type: str = "Bearer"
    expires_in: int
    refresh_expires_in: int


class UserResponse(APIModel):
    id: uuid.UUID
    email: str
    full_name: str
    status: str
    is_platform_admin: bool
    email_verified: bool
    last_login_at: datetime | None
    created_at: datetime


class MeResponse(APIModel):
    user: UserResponse
    organization_id: uuid.UUID | None
    role: str | None
    permissions: list[str]


class OIDCLoginRequest(BaseModel):
    id_token: str
    organization_id: uuid.UUID | None = None


# -------------------------------------------------------------- organizations
class OrganizationCreateRequest(BaseModel):
    slug: str = Field(min_length=3, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*[a-z0-9]$")
    legal_name: str = Field(min_length=2, max_length=200)
    trade_name: str | None = Field(default=None, max_length=200)
    organization_type: Literal["FINTECH", "MERCHANT", "MARKETPLACE", "BANK", "INTERNAL"] = "FINTECH"
    country_code: str = Field(default="BR", min_length=2, max_length=2)
    functional_currency: str = Field(default="BRL", pattern=CURRENCY_PATTERN)

    @field_validator("functional_currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        return normalize_currency(v)


class OrganizationResponse(APIModel):
    id: uuid.UUID
    slug: str
    legal_name: str
    trade_name: str | None
    organization_type: str
    status: str
    country_code: str
    functional_currency: str
    created_at: datetime


class MemberInviteRequest(BaseModel):
    user_id: uuid.UUID
    role: Literal["OWNER", "ADMIN", "OPERATOR", "ANALYST", "AUDITOR", "VIEWER"]


class MembershipResponse(APIModel):
    id: uuid.UUID
    user_id: uuid.UUID
    organization_id: uuid.UUID
    role: str
    is_active: bool
    joined_at: datetime | None


# ----------------------------------------------------------------- accounts
class AccountCreateRequest(BaseModel):
    display_name: str = Field(min_length=2, max_length=160)
    account_type: Literal[
        "CHECKING", "SAVINGS", "WALLET", "MERCHANT", "INTERNAL", "CLEARING"
    ] = "CHECKING"
    currency: str = Field(pattern=CURRENCY_PATTERN)
    product_code: str | None = None
    holder_name: str | None = Field(default=None, max_length=200)
    holder_type: Literal["INDIVIDUAL", "BUSINESS", "ORGANIZATION"] = "INDIVIDUAL"
    document_number: str | None = Field(default=None, max_length=40)
    allows_overdraft: bool = False
    overdraft_limit: Decimal | None = Field(default=None, ge=0)
    per_transaction_limit: Decimal | None = Field(default=None, gt=0)
    daily_limit: Decimal | None = Field(default=None, gt=0)
    monthly_limit: Decimal | None = Field(default=None, gt=0)

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        return normalize_currency(v)

    @field_validator("overdraft_limit", "per_transaction_limit", "daily_limit", "monthly_limit", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class AccountStatusRequest(BaseModel):
    status: Literal["ACTIVE", "SUSPENDED", "BLOCKED", "CLOSED"]
    reason: str = Field(min_length=3, max_length=300)


class AccountResponse(APIModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    account_number: str
    display_name: str
    account_type: str
    status: str
    currency: str
    ledger_account_id: uuid.UUID | None
    allows_overdraft: bool
    created_at: datetime
    opened_at: datetime


class BalanceResponse(APIModel):
    account_id: uuid.UUID
    currency: str
    ledger_balance: Decimal
    available_balance: Decimal
    reserved_amount: Decimal
    blocked_amount: Decimal
    pending_amount: Decimal
    as_of: datetime

    @field_serializer("ledger_balance", "available_balance", "reserved_amount", "blocked_amount", "pending_amount")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class StatementLineResponse(APIModel):
    entry_id: uuid.UUID
    journal_id: uuid.UUID
    journal_number: int
    journal_type: str
    direction: str
    amount: Decimal
    currency: str
    description: str | None
    occurred_at: datetime
    running_balance: Decimal

    @field_serializer("amount", "running_balance")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class StatementResponse(APIModel):
    account_id: uuid.UUID
    account_number: str
    currency: str
    opening_balance: Decimal
    closing_balance: Decimal
    total_debits: Decimal
    total_credits: Decimal
    page: int
    page_size: int
    total: int
    items: list[StatementLineResponse]

    @field_serializer("opening_balance", "closing_balance", "total_debits", "total_credits")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


# ------------------------------------------------------------- transactions
class TransferRequest(BaseModel):
    source_account_id: uuid.UUID
    destination_account_id: uuid.UUID
    amount: Decimal = Field(gt=0)
    currency: str = Field(pattern=CURRENCY_PATTERN)
    description: str | None = Field(default=None, max_length=500)
    scheduled_for: datetime | None = None

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        return normalize_currency(v)

    @field_validator("amount", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class DepositRequest(BaseModel):
    account_id: uuid.UUID
    amount: Decimal = Field(gt=0)
    currency: str = Field(pattern=CURRENCY_PATTERN)
    description: str | None = Field(default=None, max_length=500)
    external_reference: str | None = Field(default=None, max_length=120)

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        return normalize_currency(v)

    @field_validator("amount", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class WithdrawalRequest(BaseModel):
    account_id: uuid.UUID
    amount: Decimal = Field(gt=0)
    currency: str = Field(pattern=CURRENCY_PATTERN)
    description: str | None = Field(default=None, max_length=500)

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        return normalize_currency(v)

    @field_validator("amount", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class TransactionResponse(APIModel):
    id: uuid.UUID
    reference: str
    organization_id: uuid.UUID
    transaction_type: str
    status: str
    source_account_id: uuid.UUID | None
    destination_account_id: uuid.UUID | None
    amount: Decimal
    currency: str
    functional_amount: Decimal
    functional_currency: str
    fee_amount: Decimal
    reversed_amount: Decimal
    journal_id: uuid.UUID | None
    description: str | None
    risk_level: str | None
    created_at: datetime
    completed_at: datetime | None

    @field_serializer("amount", "functional_amount", "fee_amount", "reversed_amount")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class TransactionEventResponse(APIModel):
    sequence: int
    event_type: str
    from_status: str | None
    to_status: str
    reason: str | None
    occurred_at: datetime


class TransactionDetailResponse(TransactionResponse):
    events: list[TransactionEventResponse] = []


class ReversalRequest(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0)
    reason: str = Field(min_length=3, max_length=400)

    @field_validator("amount", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class ReversalResponse(APIModel):
    original_transaction_id: uuid.UUID
    reversal_transaction_id: uuid.UUID
    original_status: str
    reversed_amount: Decimal
    is_full: bool
    journal_id: uuid.UUID | None

    @field_serializer("reversed_amount")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


# ------------------------------------------------------------------ ledger
class LedgerAccountResponse(APIModel):
    id: uuid.UUID
    code: str
    name: str
    account_class: str
    nature: str
    currency: str
    status: str
    is_postable: bool
    is_system: bool
    purpose: str | None


class JournalEntryResponse(APIModel):
    id: uuid.UUID
    line_number: int
    ledger_account_id: uuid.UUID
    direction: str
    amount: Decimal
    currency: str
    functional_amount: Decimal
    description: str | None

    @field_serializer("amount", "functional_amount")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class JournalResponse(APIModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    journal_number: int
    journal_type: str
    status: str
    currency: str
    description: str
    total_debit: Decimal
    total_credit: Decimal
    entry_count: int
    posted_at: datetime | None
    reference_type: str | None
    reference_id: uuid.UUID | None

    @field_serializer("total_debit", "total_credit")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class JournalDetailResponse(JournalResponse):
    entries: list[JournalEntryResponse] = []


# ---------------------------------------------------------------- payments
class PaymentCreateRequest(BaseModel):
    source_account_id: uuid.UUID
    amount: Decimal = Field(gt=0)
    currency: str = Field(pattern=CURRENCY_PATTERN)
    provider_code: str | None = Field(default=None, max_length=40)
    description: str | None = Field(default=None, max_length=500)
    destination_account_id: uuid.UUID | None = None
    external_reference: str | None = Field(default=None, max_length=120)
    auto_authorize: bool = True
    metadata: dict[str, Any] | None = None

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        return normalize_currency(v)

    @field_validator("amount", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class PaymentResponse(APIModel):
    id: uuid.UUID
    reference: str
    organization_id: uuid.UUID
    status: str
    provider_code: str
    provider_payment_id: str | None
    source_account_id: uuid.UUID | None
    amount: Decimal
    currency: str
    fee_amount: Decimal
    refunded_amount: Decimal
    attempt_count: int
    failure_code: str | None
    failure_reason: str | None
    created_at: datetime
    authorized_at: datetime | None
    captured_at: datetime | None
    settled_at: datetime | None

    @field_serializer("amount", "fee_amount", "refunded_amount")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class PaymentCaptureRequest(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0)
    provider_fee: Decimal | None = Field(default=None, ge=0)

    @field_validator("amount", "provider_fee", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class RefundCreateRequest(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0)
    reason: str | None = Field(default=None, max_length=400)

    @field_validator("amount", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class RefundResponse(APIModel):
    id: uuid.UUID
    payment_id: uuid.UUID
    reference: str
    amount: Decimal
    currency: str
    status: str
    reason: str | None
    created_at: datetime
    processed_at: datetime | None

    @field_serializer("amount")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class WebhookResponse(APIModel):
    id: uuid.UUID
    provider_code: str
    external_event_id: str
    event_type: str
    processed: bool
    duplicate: bool = False
    processing_error: str | None


# ------------------------------------------------------------ reservations
class ReservationCreateRequest(BaseModel):
    account_id: uuid.UUID
    amount: Decimal = Field(gt=0)
    currency: str = Field(pattern=CURRENCY_PATTERN)
    ttl_seconds: int | None = Field(default=None, ge=30, le=86400 * 7)
    purpose: str | None = Field(default=None, max_length=120)
    reference_type: str | None = Field(default=None, max_length=40)
    reference_id: uuid.UUID | None = None

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        return normalize_currency(v)

    @field_validator("amount", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class ReservationResponse(APIModel):
    id: uuid.UUID
    account_id: uuid.UUID
    reference: str
    amount: Decimal
    currency: str
    status: str
    purpose: str | None
    expires_at: datetime
    confirmed_at: datetime | None
    released_at: datetime | None
    expired_at: datetime | None
    created_at: datetime

    @field_serializer("amount")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class ReservationReleaseRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


# --------------------------------------------------------------- currencies
class CurrencyResponse(APIModel):
    code: str
    name: str
    exponent: int
    symbol: str | None
    is_active: bool
    is_functional: bool


class ExchangeQuoteRequest(BaseModel):
    source_currency: str = Field(pattern=CURRENCY_PATTERN)
    target_currency: str = Field(pattern=CURRENCY_PATTERN)
    source_amount: Decimal = Field(gt=0)
    ttl_seconds: int = Field(default=120, ge=10, le=3600)
    spread_bps: int | None = Field(default=None, ge=0, le=10000)
    fee_rate: Decimal | None = Field(default=None, ge=0, lt=1)

    @field_validator("source_currency", "target_currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        return normalize_currency(v)

    @field_validator("source_amount", "fee_rate", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class ExchangeQuoteResponse(APIModel):
    quote_id: uuid.UUID
    source_currency: str
    target_currency: str
    source_amount: Decimal
    target_amount: Decimal
    applied_rate: Decimal
    spread_bps: int
    fee_amount: Decimal
    expires_at: datetime
    status: str

    @field_serializer("source_amount", "target_amount", "applied_rate", "fee_amount")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class ConversionRequest(BaseModel):
    quote_id: uuid.UUID
    source_account_id: uuid.UUID
    target_account_id: uuid.UUID
    description: str | None = Field(default=None, max_length=500)


class ConversionResponse(APIModel):
    transaction_id: uuid.UUID
    reference: str
    quote_id: uuid.UUID
    source_currency: str
    source_amount: Decimal
    target_currency: str
    target_amount: Decimal
    applied_rate: Decimal
    spread_bps: int
    fee_amount: Decimal
    journal_ids: list[uuid.UUID]

    @field_serializer("source_amount", "target_amount", "applied_rate", "fee_amount")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class ExchangeRateResponse(APIModel):
    base_currency: str
    quote_currency: str
    rate: Decimal
    source: str | None = None
    quoted_at: datetime

    @field_serializer("rate")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


# -------------------------------------------------------------------- fees
class FeeRuleCreateRequest(BaseModel):
    code: str = Field(min_length=2, max_length=60, pattern=r"^[A-Za-z0-9_]+$")
    name: str = Field(min_length=2, max_length=160)
    currency: str = Field(pattern=CURRENCY_PATTERN)
    calculation_type: Literal["FIXED", "PERCENTAGE", "TIERED", "MIXED"]
    fixed_amount: Decimal | None = Field(default=None, ge=0)
    percentage_rate: Decimal | None = Field(default=None, ge=0, le=1)
    minimum_fee: Decimal | None = Field(default=None, ge=0)
    maximum_fee: Decimal | None = Field(default=None, ge=0)
    tiers: list[dict[str, Any]] | None = None
    transaction_type: str | None = None
    description: str | None = Field(default=None, max_length=500)

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        return normalize_currency(v)

    @field_validator("fixed_amount", "percentage_rate", "minimum_fee", "maximum_fee", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class FeeRuleVersionResponse(APIModel):
    version: int
    calculation_type: str
    fixed_amount: Decimal | None
    percentage_rate: Decimal | None
    minimum_fee: Decimal | None
    maximum_fee: Decimal | None

    @field_serializer("fixed_amount", "percentage_rate", "minimum_fee", "maximum_fee")
    def _ser(self, value: Decimal | None) -> str | None:
        return f"{value:f}" if value is not None else None


class FeeRuleResponse(APIModel):
    id: uuid.UUID
    code: str
    name: str
    description: str | None
    currency: str
    transaction_type: str | None
    is_active: bool
    current_version: int
    created_at: datetime


# --------------------------------------------------------- reconciliation
class ReconciliationRunRequest(BaseModel):
    source_type: Literal["PAYMENT_PROVIDER", "CSV_FILE", "JSON_FILE", "SETTLEMENT_FILE"]
    period_start: datetime
    period_end: datetime
    provider_code: str | None = None
    time_tolerance_seconds: int = Field(default=300, ge=0, le=86400)
    amount_tolerance: Decimal = Field(default=Decimal("0"), ge=0)
    records: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("amount_tolerance", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class ReconciliationItemResponse(APIModel):
    id: uuid.UUID
    status: str
    external_reference: str | None
    internal_reference: str | None
    external_amount: Decimal | None
    internal_amount: Decimal | None
    difference: Decimal | None
    external_currency: str | None
    internal_currency: str | None
    match_strategy: str | None
    exception_reason: str | None

    @field_serializer("external_amount", "internal_amount", "difference")
    def _ser(self, value: Decimal | None) -> str | None:
        return f"{value:f}" if value is not None else None


class ReconciliationRunResponse(APIModel):
    id: uuid.UUID
    reference: str
    source_type: str
    status: str
    period_start: datetime
    period_end: datetime
    total_external: int
    total_internal: int
    matched_count: int
    mismatched_count: int
    missing_internal_count: int
    missing_external_count: int
    duplicate_count: int
    review_count: int
    summary: dict[str, Any] | None
    started_at: datetime | None
    completed_at: datetime | None


class ReconciliationResolveRequest(BaseModel):
    resolution: Literal["RESOLVED", "IGNORED", "MATCHED", "UNDER_REVIEW"]
    note: str = Field(min_length=3, max_length=1000)


# -------------------------------------------------------------------- risk
class RiskAssessmentResponse(APIModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    account_id: uuid.UUID | None
    transaction_id: uuid.UUID | None
    score: int
    level: str
    decision: str
    triggered_rules: list[dict[str, Any]] | None
    evidence: dict[str, Any] | None
    review_status: str
    evaluated_at: datetime
    evaluation_ms: int | None


class RiskReviewRequest(BaseModel):
    approved: bool
    note: str = Field(min_length=3, max_length=1000)


# ----------------------------------------------------------------- reports
class TransactionReportResponse(APIModel):
    currency: str | None
    period_start: datetime
    period_end: datetime
    total_transactions: int
    completed_transactions: int
    failed_transactions: int
    reversed_transactions: int
    total_volume: Decimal
    successful_volume: Decimal
    average_transaction_value: Decimal
    total_deposits: Decimal
    total_withdrawals: Decimal
    reversal_rate: float
    success_rate: float
    by_type: list[dict[str, Any]]

    @field_serializer(
        "total_volume",
        "successful_volume",
        "average_transaction_value",
        "total_deposits",
        "total_withdrawals",
    )
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class FeesReportResponse(APIModel):
    currency: str
    period_start: datetime
    period_end: datetime
    total_fees: Decimal
    total_waived: Decimal
    assessment_count: int
    by_rule: list[dict[str, Any]]

    @field_serializer("total_fees", "total_waived")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


class BalancesReportResponse(APIModel):
    currency: str
    as_of: datetime
    total_ledger_balance: Decimal
    total_available_balance: Decimal
    total_reserved: Decimal
    total_blocked: Decimal
    account_count: int
    by_account_type: list[dict[str, Any]]

    @field_serializer(
        "total_ledger_balance", "total_available_balance", "total_reserved", "total_blocked"
    )
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"


# ------------------------------------------------------------------- audit
class AuditLogResponse(APIModel):
    id: uuid.UUID
    sequence: int
    actor_id: uuid.UUID | None
    actor_type: str
    action: str
    resource_type: str
    resource_id: str | None
    outcome: str
    justification: str | None
    request_id: str | None
    correlation_id: str | None
    occurred_at: datetime
    entry_hash: str


# ------------------------------------------------------------------- admin
class HealthResponse(APIModel):
    status: str
    version: str
    environment: str
    database: str
    redis: str
    outbox_backlog: int
    uptime_seconds: float


class OperationItem(APIModel):
    name: str
    status: str
    detail: str | None = None


class OperationsResponse(APIModel):
    generated_at: datetime
    outbox: dict[str, Any]
    workers: list[dict[str, Any]]
    reservations: dict[str, Any]
    idempotency: dict[str, Any]
    reconciliation: dict[str, Any]


class LimitsCreateRequest(BaseModel):
    scope: Literal["ACCOUNT", "PRODUCT", "ORGANIZATION", "MEMBERSHIP"] = "ORGANIZATION"
    scope_id: uuid.UUID | None = None
    currency: str = Field(pattern=CURRENCY_PATTERN)
    window: Literal["PER_TRANSACTION", "DAILY", "MONTHLY", "TOTAL"]
    max_amount: Decimal = Field(gt=0)
    max_count: int | None = Field(default=None, gt=0)
    transaction_type: str | None = None
    description: str | None = Field(default=None, max_length=300)
    priority: int = Field(default=100, ge=0, le=10000)

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        return normalize_currency(v)

    @field_validator("max_amount", mode="before")
    @classmethod
    def _decimal(cls, v: Any) -> Any:
        return _to_decimal(v)


class LimitResponse(APIModel):
    id: uuid.UUID
    scope: str
    scope_id: uuid.UUID | None
    currency: str
    limit_window: str
    max_amount: Decimal
    max_count: int | None
    transaction_type: str | None
    is_active: bool

    @field_serializer("max_amount")
    def _ser(self, value: Decimal) -> str:
        return f"{value:f}"

