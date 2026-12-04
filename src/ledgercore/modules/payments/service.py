"""Payment orchestration: authorization, capture, settlement, refunds, webhooks.

Accounting model for a payment (all legs balanced):

1. **Authorize** — no ledger entry. Only the customer's available balance is
   held via a reservation, so funds cannot be double-spent while the provider
   decides.
2. **Capture** — the hold is consumed and value moves from the customer to the
   provider clearing account:
   ``DEBIT customer_deposit / CREDIT clearing``.
3. **Settle** — clearing is drained into the settlement account, net of the
   provider fee: ``DEBIT clearing / CREDIT settlement`` plus
   ``DEBIT provider_fees / CREDIT settlement`` for the fee.
4. **Refund** — the inverse of capture, capped by ``refundable_amount``.

Provider webhooks drive delayed confirmation for the asynchronous provider.
Delivery is at-least-once, so ``webhook_events`` deduplicates by
``(provider_code, external_event_id)``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import Account, AccountStatus
from ledgercore.modules.balances.service import BalanceService
from ledgercore.modules.ledger.models import EntryDirection, JournalType
from ledgercore.modules.ledger.service import JournalLine, LedgerService
from ledgercore.modules.payments.models import (
    PAYMENT_TRANSITIONS,
    PaymentAttempt,
    PaymentOrder,
    PaymentStatus,
    ProviderConfig,
    Refund,
    RefundStatus,
    WebhookEvent,
)
from ledgercore.modules.payments.providers import (
    ProviderRequest,
    ProviderResponse,
    adapter_for,
)
from ledgercore.modules.reservations.service import ReservationService
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import (
    ConflictError,
    InvalidStateTransitionError,
    NotFoundError,
    ProviderError,
    ValidationError,
)
from ledgercore.shared.money import Money, quantize
from ledgercore.shared.observability.metrics import metrics
from ledgercore.shared.security import verify_signature


@dataclass(slots=True)
class PaymentResult:
    payment: PaymentOrder
    attempt: PaymentAttempt | None
    reservation_id: uuid.UUID | None = None


class PaymentService:
    """Payment lifecycle orchestration."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.ledger = LedgerService(session, self.settings)
        self.balances = BalanceService(session, self.settings)
        self.reservations = ReservationService(session, self.settings)

    # ---------------------------------------------------------------- helpers
    def get_payment(self, payment_id: uuid.UUID, organization_id: uuid.UUID) -> PaymentOrder:
        payment = self.session.get(PaymentOrder, payment_id)
        if payment is None or payment.organization_id != organization_id:
            raise NotFoundError(f"payment {payment_id} not found")
        return payment

    def _provider(self, code: str) -> ProviderConfig:
        config = self.session.execute(
            select(ProviderConfig).where(ProviderConfig.code == code)
        ).scalar_one_or_none()
        if config is None or not config.is_active:
            raise NotFoundError(f"payment provider {code} is not available")
        return config

    def _transition(self, payment: PaymentOrder, target: PaymentStatus) -> None:
        allowed = PAYMENT_TRANSITIONS.get(payment.status, frozenset())
        if target.value not in allowed:
            raise InvalidStateTransitionError(
                f"illegal payment transition {payment.status} -> {target.value}",
                details={"from": payment.status, "to": target.value},
            )
        payment.status = target.value

    def _record_attempt(
        self,
        payment: PaymentOrder,
        *,
        operation: str,
        response: ProviderResponse,
        request_payload: dict[str, Any],
        status: str | None = None,
    ) -> PaymentAttempt:
        payment.attempt_count = (payment.attempt_count or 0) + 1
        attempt = PaymentAttempt(
            payment_id=payment.id,
            attempt_number=payment.attempt_count,
            operation=operation,
            provider_code=payment.provider_code,
            status=status or response.status,
            request_payload=request_payload,
            response_payload=response.raw,
            provider_reference=response.provider_reference,
            error_code=response.error_code,
            error_message=response.error_message,
            latency_ms=response.latency_ms,
            timed_out=response.status == "TIMEOUT",
            started_at=utcnow(),
            finished_at=utcnow(),
        )
        self.session.add(attempt)
        self.session.flush()
        metrics.payments_total.labels(provider=payment.provider_code, status=attempt.status).inc()
        return attempt

    def _account(self, account_id: uuid.UUID, organization_id: uuid.UUID) -> Account:
        account = self.session.get(Account, account_id)
        if account is None or account.organization_id != organization_id:
            raise NotFoundError(f"account {account_id} not found")
        return account

    def _system_account(self, organization_id: uuid.UUID, code: str, currency: str):
        account = self.ledger.get_account_by_code(organization_id, code, currency)
        if account is None:
            raise NotFoundError(f"system ledger account {code}/{currency} is missing")
        return account

    # ----------------------------------------------------------------- create
    def create_payment(
        self,
        *,
        organization_id: uuid.UUID,
        source_account_id: uuid.UUID,
        amount: Decimal,
        currency: str,
        provider_code: str | None = None,
        description: str | None = None,
        destination_account_id: uuid.UUID | None = None,
        external_reference: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        created_by: uuid.UUID | None = None,
        auto_authorize: bool = True,
    ) -> PaymentResult:
        provider_config = self._provider(provider_code or self.settings.payment_default_provider)
        source = self._account(source_account_id, organization_id)
        if source.status != AccountStatus.ACTIVE.value:
            raise ValidationError(
                "source account is not active for payments",
                code="account_not_operable",
                details={"status": source.status},
            )
        money = Money(quantize(amount, currency), currency)
        if not money.is_positive():
            raise ValidationError("payment amount must be positive", code="amount_not_positive")
        if source.currency != money.currency:
            raise ValidationError(
                "payment currency must match the source account currency",
                code="currency_mismatch",
            )

        payment = PaymentOrder(
            organization_id=organization_id,
            reference=f"PAY-{uuid.uuid4().hex[:20].upper()}",
            external_reference=external_reference,
            idempotency_key=idempotency_key,
            status=PaymentStatus.CREATED.value,
            source_account_id=source.id,
            destination_account_id=destination_account_id,
            provider_code=provider_config.code,
            amount=money.amount,
            currency=money.currency,
            description=description,
            metadata_json=metadata,
        )
        self.session.add(payment)
        self.session.flush()
        enqueue_event(
            self.session,
            event_type=EventType.PAYMENT_CREATED,
            aggregate_type="payment",
            aggregate_id=payment.id,
            organization_id=organization_id,
            payload={
                "payment_id": payment.id,
                "reference": payment.reference,
                "amount": payment.amount,
                "currency": payment.currency,
                "provider": payment.provider_code,
            },
            settings=self.settings,
        )
        if not auto_authorize:
            return PaymentResult(payment=payment, attempt=None)

        return self.authorize(
            payment_id=payment.id, organization_id=organization_id, actor_id=created_by
        )

    # -------------------------------------------------------------- authorize
    def authorize(
        self,
        *,
        payment_id: uuid.UUID,
        organization_id: uuid.UUID,
        actor_id: uuid.UUID | None = None,
    ) -> PaymentResult:
        payment = self.get_payment(payment_id, organization_id)
        if payment.status != PaymentStatus.CREATED.value:
            raise ConflictError(
                f"payment is {payment.status} and cannot be authorized",
                code="payment_not_authorizable",
            )
        source = self._account(payment.source_account_id, organization_id)  # type: ignore[arg-type]
        money = Money(Decimal(payment.amount), payment.currency)

        # Hold the funds first: the provider must never see a request we
        # cannot honour.
        reservation = self.reservations.create(
            organization_id=organization_id,
            account_id=source.id,
            amount=money.amount,
            currency=money.currency,
            purpose=f"payment:{payment.reference}",
            reference_type="payment",
            reference_id=payment.id,
            created_by=actor_id,
        )

        self._transition(payment, PaymentStatus.AUTHORIZING)
        config = self._provider(payment.provider_code)
        adapter = adapter_for(config, self.settings)
        request = ProviderRequest(
            payment_reference=payment.reference,
            amount=money.amount,
            currency=money.currency,
            description=payment.description,
            metadata=payment.metadata_json or {},
        )
        try:
            response = adapter.authorize(request)
        except ProviderError as exc:
            self._record_attempt(
                payment,
                operation="authorize",
                response=ProviderResponse(
                    status="FAILED",
                    provider_reference=None,
                    latency_ms=0,
                    error_code=exc.code,
                    error_message=exc.message,
                ),
                request_payload={"reference": payment.reference},
            )
            self._transition(payment, PaymentStatus.FAILED)
            payment.failure_code = exc.code
            payment.failure_reason = exc.message
            self.reservations.release(
                reservation_id=reservation.id,
                organization_id=organization_id,
                reason="provider unavailable",
                actor_id=actor_id,
                cancel=True,
            )
            enqueue_event(
                self.session,
                event_type=EventType.PAYMENT_FAILED,
                aggregate_type="payment",
                aggregate_id=payment.id,
                organization_id=organization_id,
                payload={"payment_id": payment.id, "reason": exc.message, "code": exc.code},
                settings=self.settings,
            )
            return PaymentResult(payment=payment, attempt=None, reservation_id=reservation.id)

        attempt = self._record_attempt(
            payment,
            operation="authorize",
            response=response,
            request_payload={"reference": payment.reference, "amount": str(money.amount)},
        )

        if response.status == "AUTHORIZED":
            payment.provider_payment_id = response.provider_reference
            payment.authorized_at = utcnow()
            self._transition(payment, PaymentStatus.AUTHORIZED)
            enqueue_event(
                self.session,
                event_type=EventType.PAYMENT_AUTHORIZED,
                aggregate_type="payment",
                aggregate_id=payment.id,
                organization_id=organization_id,
                payload={
                    "payment_id": payment.id,
                    "provider": payment.provider_code,
                    "provider_reference": response.provider_reference,
                    "amount": str(payment.amount),
                },
                settings=self.settings,
            )
            return PaymentResult(payment=payment, attempt=attempt, reservation_id=reservation.id)

        if response.status == "PENDING":
            # Asynchronous provider: stay AUTHORIZING until the webhook lands.
            payment.provider_payment_id = response.provider_reference
            enqueue_event(
                self.session,
                event_type=EventType.PAYMENT_AUTHORIZED,
                aggregate_type="payment",
                aggregate_id=payment.id,
                organization_id=organization_id,
                payload={
                    "payment_id": payment.id,
                    "provider": payment.provider_code,
                    "provider_reference": response.provider_reference,
                    "pending": True,
                },
                settings=self.settings,
            )
            return PaymentResult(payment=payment, attempt=attempt, reservation_id=reservation.id)

        if response.status == "TIMEOUT":
            # Timeout is not a definitive decline: keep the payment in
            # AUTHORIZING so the webhook can still confirm or fail it.
            payment.failure_code = "provider_timeout"
            payment.failure_reason = response.error_message
            enqueue_event(
                self.session,
                event_type=EventType.PAYMENT_FAILED,
                aggregate_type="payment",
                aggregate_id=payment.id,
                organization_id=organization_id,
                payload={"payment_id": payment.id, "timeout": True},
                settings=self.settings,
            )
            return PaymentResult(payment=payment, attempt=attempt, reservation_id=reservation.id)

        # Rejected / failed: release the hold and close the payment.
        self._transition(
            payment,
            PaymentStatus.REJECTED if response.status == "REJECTED" else PaymentStatus.FAILED,
        )
        payment.failure_code = response.error_code
        payment.failure_reason = response.error_message
        self.reservations.release(
            reservation_id=reservation.id,
            organization_id=organization_id,
            reason=response.error_message or "authorization declined",
            actor_id=actor_id,
            cancel=True,
        )
        enqueue_event(
            self.session,
            event_type=(
                EventType.PAYMENT_REJECTED if response.status == "REJECTED" else EventType.PAYMENT_FAILED
            ),
            aggregate_type="payment",
            aggregate_id=payment.id,
            organization_id=organization_id,
            payload={
                "payment_id": payment.id,
                "code": response.error_code,
                "reason": response.error_message,
            },
            settings=self.settings,
        )
        return PaymentResult(payment=payment, attempt=attempt, reservation_id=reservation.id)

    # ---------------------------------------------------------------- capture
    def capture(
        self,
        *,
        payment_id: uuid.UUID,
        organization_id: uuid.UUID,
        amount: Decimal | None = None,
        actor_id: uuid.UUID | None = None,
    ) -> PaymentResult:
        payment = self.get_payment(payment_id, organization_id)
        if payment.status != PaymentStatus.AUTHORIZED.value:
            raise ConflictError(
                f"payment is {payment.status}; only AUTHORIZED payments can be captured",
                code="payment_not_capturable",
            )
        captured = quantize(Decimal(amount), payment.currency) if amount else Decimal(payment.amount)
        if captured <= 0 or captured > Decimal(payment.amount):
            raise ValidationError(
                "capture amount must be positive and at most the authorized amount",
                code="capture_amount_invalid",
            )

        config = self._provider(payment.provider_code)
        adapter = adapter_for(config, self.settings)
        response = adapter.capture(payment.provider_payment_id or payment.reference, captured)
        self._record_attempt(
            payment,
            operation="capture",
            response=response,
            request_payload={"amount": str(captured)},
        )
        if response.status in ("FAILED", "REJECTED", "TIMEOUT"):
            payment.failure_code = response.error_code
            payment.failure_reason = response.error_message
            self._transition(payment, PaymentStatus.FAILED)
            return PaymentResult(payment=payment, attempt=None)

        self._transition(payment, PaymentStatus.CAPTURING)
        source = self._account(payment.source_account_id, organization_id)  # type: ignore[arg-type]
        customer_ledger = self.ledger.get_account(source.ledger_account_id)  # type: ignore[arg-type]
        clearing = self._system_account(organization_id, "1020", payment.currency)

        journal = self.ledger.post_journal(
            organization_id=organization_id,
            journal_type=JournalType.PAYMENT,
            currency=payment.currency,
            description=f"Payment capture {payment.reference}",
            lines=[
                JournalLine(
                    ledger_account_id=customer_ledger.id,
                    direction=EntryDirection.DEBIT,
                    amount=captured,
                    currency=payment.currency,
                    description=f"Payment {payment.reference}",
                ),
                JournalLine(
                    ledger_account_id=clearing.id,
                    direction=EntryDirection.CREDIT,
                    amount=captured,
                    currency=payment.currency,
                    description="In-flight to provider",
                ),
            ],
            reference_type="payment",
            reference_id=payment.id,
            posted_by=actor_id,
        )
        payment.journal_id = journal.journal.id
        self.balances.apply(
            source,
            ledger_delta=-captured,
            change_type="PAYMENT_CAPTURE",
            reference_type="payment",
            reference_id=payment.id,
            journal_id=journal.journal.id,
            description=payment.description,
        )

        # Consume the reservation created during authorization (if any).
        reservation = self.session.execute(
            select(__import__("ledgercore.modules.reservations.models", fromlist=["Reservation"]).Reservation)
            .where(
                __import__("ledgercore.modules.reservations.models", fromlist=["Reservation"]).Reservation.reference_type
                == "payment",
                __import__("ledgercore.modules.reservations.models", fromlist=["Reservation"]).Reservation.reference_id
                == payment.id,
            )
        ).scalars().first()
        if reservation is not None and reservation.status == "ACTIVE":
            self.reservations.confirm(
                reservation_id=reservation.id,
                organization_id=organization_id,
                transaction_id=None,
                actor_id=actor_id,
                reason="payment captured",
            )

        payment.captured_at = utcnow()
        self._transition(payment, PaymentStatus.CAPTURED)
        enqueue_event(
            self.session,
            event_type=EventType.PAYMENT_CAPTURED,
            aggregate_type="payment",
            aggregate_id=payment.id,
            organization_id=organization_id,
            payload={
                "payment_id": payment.id,
                "amount": str(captured),
                "journal_id": journal.journal.id,
            },
            settings=self.settings,
        )
        return PaymentResult(payment=payment, attempt=None)

    # ---------------------------------------------------------------- settle
    def settle(
        self,
        *,
        payment_id: uuid.UUID,
        organization_id: uuid.UUID,
        provider_fee: Decimal | None = None,
        actor_id: uuid.UUID | None = None,
    ) -> PaymentResult:
        payment = self.get_payment(payment_id, organization_id)
        if payment.status not in (PaymentStatus.CAPTURED.value, PaymentStatus.CAPTURING.value):
            raise ConflictError(
                f"payment is {payment.status}; only captured payments can settle",
                code="payment_not_settleable",
            )
        amount = Decimal(payment.amount) - Decimal(payment.refunded_amount or 0)
        fee = quantize(Decimal(provider_fee), payment.currency) if provider_fee else Decimal(0)
        if fee < 0 or fee >= amount:
            raise ValidationError("provider fee must be non-negative and below the amount", code="fee_invalid")
        net = amount - fee

        clearing = self._system_account(organization_id, "1020", payment.currency)
        settlement = self._system_account(organization_id, "1010", payment.currency)
        # Clearing is an ASSET holding funds in flight: settling it means
        # crediting it (the asset decreases) and debiting the destination.
        #   DEBIT  settlement (asset ↑)   net
        #   DEBIT  provider fees (expense ↑) fee
        #   CREDIT clearing (asset ↓)     amount
        # Debits == credits == amount, which is exactly what leaves clearing.
        lines = [
            JournalLine(
                ledger_account_id=settlement.id,
                direction=EntryDirection.DEBIT,
                amount=net,
                currency=payment.currency,
                description="Settlement in",
            ),
            JournalLine(
                ledger_account_id=clearing.id,
                direction=EntryDirection.CREDIT,
                amount=amount,
                currency=payment.currency,
                description="Clearing out",
            ),
        ]
        if fee > 0:
            provider_fee_account = self._system_account(organization_id, "5010", payment.currency)
            lines.append(
                JournalLine(
                    ledger_account_id=provider_fee_account.id,
                    direction=EntryDirection.DEBIT,
                    amount=fee,
                    currency=payment.currency,
                    description="Provider fee",
                )
            )
        journal = self.ledger.post_journal(
            organization_id=organization_id,
            journal_type=JournalType.SETTLEMENT,
            currency=payment.currency,
            description=f"Payment settlement {payment.reference}",
            lines=lines,
            reference_type="payment",
            reference_id=payment.id,
            posted_by=actor_id,
        )
        payment.settlement_journal_id = journal.journal.id
        payment.fee_amount = fee
        payment.net_amount = net
        payment.settled_at = utcnow()
        self._transition(payment, PaymentStatus.SETTLING)
        self._transition(payment, PaymentStatus.SETTLED)
        enqueue_event(
            self.session,
            event_type=EventType.PAYMENT_SETTLED,
            aggregate_type="payment",
            aggregate_id=payment.id,
            organization_id=organization_id,
            payload={
                "payment_id": payment.id,
                "amount": str(amount),
                "fee": str(fee),
                "net": str(net),
                "journal_id": journal.journal.id,
            },
            settings=self.settings,
        )
        return PaymentResult(payment=payment, attempt=None)

    # ----------------------------------------------------------------- refund
    def refund(
        self,
        *,
        payment_id: uuid.UUID,
        organization_id: uuid.UUID,
        amount: Decimal | None = None,
        reason: str | None = None,
        idempotency_key: str | None = None,
        actor_id: uuid.UUID | None = None,
    ) -> Refund:
        payment = self.get_payment(payment_id, organization_id)
        if payment.status not in (
            PaymentStatus.CAPTURED.value,
            PaymentStatus.SETTLED.value,
            PaymentStatus.PARTIALLY_REFUNDED.value,
        ):
            raise ConflictError(
                f"payment is {payment.status}; only captured or settled payments can be refunded",
                code="payment_not_refundable",
            )
        refundable = Decimal(payment.refundable_amount)
        requested = quantize(Decimal(amount), payment.currency) if amount else refundable
        if requested <= 0:
            raise ValidationError("refund amount must be positive", code="amount_not_positive")
        if requested > refundable:
            raise ValidationError(
                "refund amount exceeds the refundable amount",
                code="refund_exceeds_refundable",
                details={"refundable": str(refundable), "requested": str(requested)},
            )

        config = self._provider(payment.provider_code)
        adapter = adapter_for(config, self.settings)
        response = adapter.refund(
            payment.provider_payment_id or payment.reference, requested, reason=reason
        )
        refund = Refund(
            organization_id=organization_id,
            payment_id=payment.id,
            reference=f"REF-{uuid.uuid4().hex[:20].upper()}",
            idempotency_key=idempotency_key,
            amount=requested,
            currency=payment.currency,
            status=RefundStatus.PENDING.value,
            reason=reason,
            provider_refund_id=response.provider_reference,
            created_by=actor_id,
        )
        self.session.add(refund)
        self.session.flush()

        if response.status in ("FAILED", "REJECTED", "TIMEOUT"):
            refund.status = RefundStatus.FAILED.value
            refund.failure_reason = response.error_message or "provider refused the refund"
            self.session.flush()
            return refund

        # Compensating journal: clearing -> customer.
        source = self._account(payment.source_account_id, organization_id)  # type: ignore[arg-type]
        customer_ledger = self.ledger.get_account(source.ledger_account_id)  # type: ignore[arg-type]
        clearing = self._system_account(organization_id, "1020", payment.currency)
        journal = self.ledger.post_journal(
            organization_id=organization_id,
            journal_type=JournalType.REFUND,
            currency=payment.currency,
            description=f"Payment refund {payment.reference}",
            lines=[
                JournalLine(
                    ledger_account_id=clearing.id,
                    direction=EntryDirection.DEBIT,
                    amount=requested,
                    currency=payment.currency,
                    description="Refund out",
                ),
                JournalLine(
                    ledger_account_id=customer_ledger.id,
                    direction=EntryDirection.CREDIT,
                    amount=requested,
                    currency=payment.currency,
                    description=f"Refund to {source.account_number}",
                ),
            ],
            reference_type="refund",
            reference_id=refund.id,
            posted_by=actor_id,
        )
        refund.journal_id = journal.journal.id
        refund.status = RefundStatus.COMPLETED.value
        refund.processed_at = utcnow()
        self.balances.apply(
            source,
            ledger_delta=requested,
            change_type="PAYMENT_REFUND",
            reference_type="refund",
            reference_id=refund.id,
            journal_id=journal.journal.id,
            description=reason,
        )

        payment.refunded_amount = Decimal(payment.refunded_amount or 0) + requested
        fully = payment.refunded_amount == Decimal(payment.amount)
        self._transition(
            payment,
            PaymentStatus.REFUNDED if fully else PaymentStatus.PARTIALLY_REFUNDED,
        )
        enqueue_event(
            self.session,
            event_type=EventType.PAYMENT_REFUNDED,
            aggregate_type="payment",
            aggregate_id=payment.id,
            organization_id=organization_id,
            payload={
                "payment_id": payment.id,
                "refund_id": refund.id,
                "amount": str(requested),
                "is_full": fully,
                "journal_id": journal.journal.id,
            },
            settings=self.settings,
        )
        self.session.flush()
        return refund

    # ----------------------------------------------------------------- cancel
    def cancel(
        self,
        *,
        payment_id: uuid.UUID,
        organization_id: uuid.UUID,
        reason: str,
        actor_id: uuid.UUID | None = None,
    ) -> PaymentOrder:
        payment = self.get_payment(payment_id, organization_id)
        if payment.status not in (
            PaymentStatus.CREATED.value,
            PaymentStatus.AUTHORIZING.value,
            PaymentStatus.AUTHORIZED.value,
        ):
            raise ConflictError(
                f"payment is {payment.status} and cannot be cancelled", code="payment_not_cancellable"
            )
        config = self._provider(payment.provider_code)
        adapter = adapter_for(config, self.settings)
        response = adapter.cancel(payment.provider_payment_id or payment.reference)
        self._record_attempt(
            payment, operation="cancel", response=response, request_payload={"reason": reason}
        )
        reservation = self.session.execute(
            select(__import__("ledgercore.modules.reservations.models", fromlist=["Reservation"]).Reservation)
            .where(
                __import__("ledgercore.modules.reservations.models", fromlist=["Reservation"]).Reservation.reference_type
                == "payment",
                __import__("ledgercore.modules.reservations.models", fromlist=["Reservation"]).Reservation.reference_id
                == payment.id,
            )
        ).scalars().first()
        if reservation is not None and reservation.status == "ACTIVE":
            self.reservations.release(
                reservation_id=reservation.id,
                organization_id=organization_id,
                reason=reason,
                actor_id=actor_id,
                cancel=True,
            )
        self._transition(payment, PaymentStatus.CANCELLED)
        payment.failure_reason = reason
        enqueue_event(
            self.session,
            event_type=EventType.PAYMENT_CANCELLED,
            aggregate_type="payment",
            aggregate_id=payment.id,
            organization_id=organization_id,
            payload={"payment_id": payment.id, "reason": reason},
            settings=self.settings,
        )
        return payment

    # --------------------------------------------------------------- webhook
    def process_webhook(
        self,
        *,
        provider_code: str,
        payload: dict[str, Any],
        raw_body: bytes,
        signature: str | None,
    ) -> WebhookEvent:
        """Verify, deduplicate and apply a provider webhook."""
        config = self._provider(provider_code)
        secrets_to_try = [config.webhook_secret, self.settings.webhook_secret_current]
        if self.settings.webhook_secret_previous:
            secrets_to_try.append(self.settings.webhook_secret_previous)
        valid = verify_signature(
            raw_body,
            signature or "",
            secrets_to_try,
            tolerance_seconds=self.settings.webhook_timestamp_tolerance_seconds,
        )
        metrics.webhooks_total.labels(
            provider=provider_code, outcome="accepted" if valid else "invalid_signature"
        ).inc()
        if not valid:
            raise ValidationError(
                "webhook signature verification failed", code="webhook_signature_invalid"
            )

        external_id = (
            payload.get("event_id")
            or payload.get("id")
            or payload.get("external_event_id")
            or f"anonymous-{uuid.uuid4()}"
        )
        event_type = payload.get("event_type") or payload.get("type") or "unknown"
        now = utcnow()

        existing = self.session.execute(
            select(WebhookEvent).where(
                WebhookEvent.provider_code == provider_code,
                WebhookEvent.external_event_id == str(external_id),
            )
        ).scalar_one_or_none()
        if existing is not None:
            metrics.webhooks_total.labels(provider=provider_code, outcome="duplicate").inc()
            existing.delivery_attempt += 1
            return existing

        event = WebhookEvent(
            provider_code=provider_code,
            external_event_id=str(external_id),
            event_type=str(event_type),
            payload=payload,
            signature=signature,
            signature_valid=True,
            processed=False,
            received_at=now,
        )
        try:
            with self.session.begin_nested():
                self.session.add(event)
                self.session.flush()
        except IntegrityError:
            return self.session.execute(
                select(WebhookEvent).where(
                    WebhookEvent.provider_code == provider_code,
                    WebhookEvent.external_event_id == str(external_id),
                )
            ).scalar_one()

        try:
            self._apply_webhook(event, payload)
            event.processed = True
            event.processed_at = utcnow()
        except Exception as exc:
            event.processing_error = f"{type(exc).__name__}: {exc}"[:600]
            event.processed = False
        self.session.flush()
        enqueue_event(
            self.session,
            event_type=EventType.WEBHOOK_RECEIVED,
            aggregate_type="webhook_event",
            aggregate_id=event.id,
            organization_id=None,
            payload={
                "webhook_id": event.id,
                "provider": provider_code,
                "event_type": event.event_type,
                "processed": event.processed,
            },
            settings=self.settings,
        )
        return event

    def _apply_webhook(self, event: WebhookEvent, payload: dict[str, Any]) -> None:
        data = payload.get("data") or payload
        reference = data.get("payment_reference") or data.get("reference")
        provider_reference = data.get("provider_reference") or data.get("payment_id")
        payment: PaymentOrder | None = None
        if reference:
            payment = self.session.execute(
                select(PaymentOrder).where(PaymentOrder.reference == str(reference))
            ).scalar_one_or_none()
        if payment is None and provider_reference:
            payment = self.session.execute(
                select(PaymentOrder).where(PaymentOrder.provider_payment_id == str(provider_reference))
            ).scalar_one_or_none()
        if payment is None:
            return
        event.payment_id = payment.id

        event_type = event.event_type.lower()
        if "authorized" in event_type or "approved" in event_type:
            if payment.status == PaymentStatus.AUTHORIZING.value:
                payment.authorized_at = utcnow()
                self._transition(payment, PaymentStatus.AUTHORIZED)
        elif "captured" in event_type:
            if payment.status == PaymentStatus.CAPTURING.value:
                payment.captured_at = utcnow()
                self._transition(payment, PaymentStatus.CAPTURED)
        elif "settled" in event_type or "paid" in event_type:
            if payment.status in (PaymentStatus.CAPTURED.value, PaymentStatus.CAPTURING.value):
                payment.settled_at = utcnow()
                if payment.status == PaymentStatus.CAPTURING.value:
                    self._transition(payment, PaymentStatus.CAPTURED)
                self._transition(payment, PaymentStatus.SETTLING)
                self._transition(payment, PaymentStatus.SETTLED)
        elif "rejected" in event_type or "declined" in event_type:
            if payment.status in (
                PaymentStatus.AUTHORIZING.value,
                PaymentStatus.CREATED.value,
            ):
                self._transition(payment, PaymentStatus.REJECTED)
                payment.failure_code = "provider_rejected"
                payment.failure_reason = "Rejected by provider webhook"
        elif "failed" in event_type:
            if payment.status in (
                PaymentStatus.AUTHORIZING.value,
                PaymentStatus.CAPTURING.value,
                PaymentStatus.SETTLING.value,
            ):
                self._transition(payment, PaymentStatus.FAILED)
                payment.failure_code = "provider_failed"
                payment.failure_reason = "Failed by provider webhook"
        elif "expired" in event_type and payment.status == PaymentStatus.AUTHORIZED.value:
            self._transition(payment, PaymentStatus.EXPIRED)
        self.session.flush()

    # ---------------------------------------------------------------- queries
    def list_payments(
        self,
        *,
        organization_id: uuid.UUID,
        status: str | None = None,
        provider_code: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[PaymentOrder], int]:
        from sqlalchemy import func

        conditions = [PaymentOrder.organization_id == organization_id]
        if status:
            conditions.append(PaymentOrder.status == status)
        if provider_code:
            conditions.append(PaymentOrder.provider_code == provider_code)
        total = self.session.execute(
            select(func.count(PaymentOrder.id)).where(*conditions)
        ).scalar_one()
        rows = list(
            self.session.execute(
                select(PaymentOrder)
                .where(*conditions)
                .order_by(PaymentOrder.created_at.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        return rows, int(total)
