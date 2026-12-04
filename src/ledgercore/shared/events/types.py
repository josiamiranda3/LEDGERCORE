"""Event type registry.

Event names are part of the public integration contract: they are versioned
and must never be renamed in place. Add a new ``*.v2`` type instead.
"""

from __future__ import annotations

from ledgercore.shared.domain import StrEnum


class EventType(StrEnum):
    # identity / tenancy
    ORGANIZATION_CREATED = "organization.created"
    MEMBERSHIP_GRANTED = "organization.membership_granted"
    USER_REGISTERED = "identity.user_registered"
    # accounts
    ACCOUNT_CREATED = "account.created"
    ACCOUNT_STATUS_CHANGED = "account.status_changed"
    ACCOUNT_CLOSED = "account.closed"
    # ledger
    JOURNAL_POSTED = "ledger.journal_posted"
    JOURNAL_REVERSED = "ledger.journal_reversed"
    BALANCE_DRIFT_DETECTED = "ledger.balance_drift_detected"
    # transactions
    TRANSACTION_CREATED = "transaction.created"
    TRANSACTION_COMPLETED = "transaction.completed"
    TRANSACTION_FAILED = "transaction.failed"
    TRANSACTION_REVERSED = "transaction.reversed"
    TRANSACTION_PARTIALLY_REVERSED = "transaction.partially_reversed"
    TRANSACTION_SCHEDULED = "transaction.scheduled"
    # payments
    PAYMENT_CREATED = "payment.created"
    PAYMENT_AUTHORIZED = "payment.authorized"
    PAYMENT_CAPTURED = "payment.captured"
    PAYMENT_SETTLED = "payment.settled"
    PAYMENT_FAILED = "payment.failed"
    PAYMENT_REJECTED = "payment.rejected"
    PAYMENT_CANCELLED = "payment.cancelled"
    PAYMENT_REFUNDED = "payment.refunded"
    WEBHOOK_RECEIVED = "payment.webhook_received"
    # reservations / limits
    RESERVATION_CREATED = "reservation.created"
    RESERVATION_CONFIRMED = "reservation.confirmed"
    RESERVATION_RELEASED = "reservation.released"
    RESERVATION_EXPIRED = "reservation.expired"
    LIMIT_EXCEEDED = "limit.exceeded"
    # fees
    FEE_ASSESSED = "fee.assessed"
    # fx
    FX_QUOTE_CREATED = "fx.quote_created"
    FX_CONVERSION_COMPLETED = "fx.conversion_completed"
    # reconciliation
    RECONCILIATION_STARTED = "reconciliation.started"
    RECONCILIATION_COMPLETED = "reconciliation.completed"
    RECONCILIATION_EXCEPTION = "reconciliation.exception"
    # risk
    RISK_ASSESSED = "risk.assessed"
    RISK_BLOCKED = "risk.blocked"
    RISK_REVIEW_REQUIRED = "risk.review_required"
    # audit
    AUDIT_RECORDED = "audit.recorded"
    # ops
    WORKER_FAILED = "ops.worker_failed"
    OUTBOX_DEAD_LETTERED = "ops.outbox_dead_lettered"
