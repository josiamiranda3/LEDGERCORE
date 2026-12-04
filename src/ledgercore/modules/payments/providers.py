"""Simulated payment provider adapters.

Two providers with deliberately different behaviour let the test suite exercise
timeouts, declines, delayed confirmation and partial refunds without touching
a real network:

* ``simulated_fast``  â€” synchronous, deterministic, low latency, declines on
  amounts tagged with an explicit decline hook.
* ``simulated_slow``  â€” high latency, can return "pending", occasionally times
  out, and only confirms settlement via a webhook.

The adapter contract is intentionally small so a real provider can be dropped
in behind the same interface.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.payments.models import ProviderConfig
from ledgercore.shared.exceptions import ProviderError
from ledgercore.shared.observability.metrics import metrics
from ledgercore.shared.security import sign_payload


@dataclass(slots=True)
class ProviderRequest:
    payment_reference: str
    amount: Decimal
    currency: str
    description: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ProviderResponse:
    """Normalized provider outcome."""

    status: str  # "AUTHORIZED" | "REJECTED" | "PENDING" | "FAILED" | "TIMEOUT"
    provider_reference: str | None
    latency_ms: int
    error_code: str | None = None
    error_message: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_success(self) -> bool:
        return self.status == "AUTHORIZED"


@runtime_checkable
class PaymentProviderAdapter(Protocol):
    """Contract every provider integration must satisfy."""

    code: str

    def authorize(self, request: ProviderRequest) -> ProviderResponse: ...

    def capture(self, provider_reference: str, amount: Decimal) -> ProviderResponse: ...

    def settle(self, provider_reference: str, amount: Decimal) -> ProviderResponse: ...

    def refund(
        self, provider_reference: str, amount: Decimal, *, reason: str | None = None
    ) -> ProviderResponse: ...

    def cancel(self, provider_reference: str) -> ProviderResponse: ...

    def build_webhook_signature(self, payload: bytes, timestamp: int | None = None) -> str: ...


class _BaseSimulatedAdapter:
    """Shared helpers for simulated adapters."""

    code: str = "simulated"

    def __init__(self, config: ProviderConfig, settings: Settings | None = None) -> None:
        self.config = config
        self.settings = settings or get_settings()

    # Hooks let tests and demos force a deterministic outcome without
    # touching production logic.
    def _forced_outcome(self, request: ProviderRequest) -> str | None:
        metadata = request.metadata or {}
        forced = metadata.get("force_outcome") or metadata.get("simulate")
        if isinstance(forced, str):
            return forced.upper()
        if request.amount == Decimal("13.13"):
            return "REJECTED"
        return None

    def _record(self, operation: str, latency_ms: int) -> None:
        metrics.payment_provider_duration.labels(provider=self.code, operation=operation).observe(
            latency_ms / 1000.0
        )

    def _reference(self, prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex[:20]}"

    def build_webhook_signature(self, payload: bytes, timestamp: int | None = None) -> str:
        return sign_payload(payload, self.config.webhook_secret or self.settings.webhook_secret_current, timestamp)

    def _decline(self, request: ProviderRequest, operation: str) -> ProviderResponse | None:
        forced = self._forced_outcome(request)
        if forced in ("DECLINED", "REJECTED"):
            self._record(operation, 12)
            return ProviderResponse(
                status="REJECTED",
                provider_reference=None,
                latency_ms=12,
                error_code="provider_declined",
                error_message="Payment declined by the simulated issuer",
                raw={"reason": "forced_decline"},
            )
        if forced == "TIMEOUT":
            self._record(operation, 5000)
            return ProviderResponse(
                status="TIMEOUT",
                provider_reference=None,
                latency_ms=5000,
                error_code="provider_timeout",
                error_message="The provider did not answer within the timeout window",
                raw={"reason": "forced_timeout"},
            )
        if forced == "PENDING":
            self._record(operation, 40)
            return ProviderResponse(
                status="PENDING",
                provider_reference=self._reference("pend"),
                latency_ms=40,
                raw={"reason": "forced_pending"},
            )
        if forced == "UNAVAILABLE":
            raise ProviderError(
                "simulated provider is unavailable", code="provider_unavailable"
            )
        return None


class FastSimulatedAdapter(_BaseSimulatedAdapter):
    """Synchronous provider: authorize and capture in one round trip."""

    code = "simulated_fast"

    def authorize(self, request: ProviderRequest) -> ProviderResponse:
        decline = self._decline(request, "authorize")
        if decline:
            return decline
        latency = 8
        self._record("authorize", latency)
        return ProviderResponse(
            status="AUTHORIZED",
            provider_reference=self._reference("fast_auth"),
            latency_ms=latency,
            raw={"provider": self.code, "mode": "synchronous"},
        )

    def capture(self, provider_reference: str, amount: Decimal) -> ProviderResponse:
        latency = 6
        self._record("capture", latency)
        return ProviderResponse(
            status="AUTHORIZED",
            provider_reference=provider_reference,
            latency_ms=latency,
            raw={"captured": str(amount)},
        )

    def settle(self, provider_reference: str, amount: Decimal) -> ProviderResponse:
        latency = 5
        self._record("settle", latency)
        return ProviderResponse(
            status="AUTHORIZED", provider_reference=provider_reference, latency_ms=latency
        )

    def refund(
        self, provider_reference: str, amount: Decimal, *, reason: str | None = None
    ) -> ProviderResponse:
        latency = 7
        self._record("refund", latency)
        return ProviderResponse(
            status="AUTHORIZED",
            provider_reference=self._reference("fast_ref"),
            latency_ms=latency,
            raw={"refunded": str(amount), "reason": reason},
        )

    def cancel(self, provider_reference: str) -> ProviderResponse:
        latency = 4
        self._record("cancel", latency)
        return ProviderResponse(status="AUTHORIZED", provider_reference=provider_reference, latency_ms=latency)


class SlowSimulatedAdapter(_BaseSimulatedAdapter):
    """Asynchronous provider: authorizes immediately but settles only on webhook.

    Also injects transient failures for a deterministic subset of references so
    retry/backoff paths are covered by tests.
    """

    code = "simulated_slow"

    def authorize(self, request: ProviderRequest) -> ProviderResponse:
        decline = self._decline(request, "authorize")
        if decline:
            return decline
        # Deterministic flakiness: references ending in an odd hex digit fail
        # the first time, exercising the retry path.
        if self.config.failure_rate and self.config.failure_rate > 0:
            digest = hashlib.sha256(request.payment_reference.encode()).hexdigest()
            if int(digest[0], 16) < int(self.config.failure_rate * 16):
                self._record("authorize", 25)
                return ProviderResponse(
                    status="FAILED",
                    provider_reference=None,
                    latency_ms=25,
                    error_code="provider_transient_error",
                    error_message="Simulated transient provider failure",
                )
        latency = self.config.latency_ms or 120
        self._record("authorize", latency)
        return ProviderResponse(
            status="PENDING",
            provider_reference=self._reference("slow_auth"),
            latency_ms=latency,
            raw={"provider": self.code, "mode": "asynchronous"},
        )

    def capture(self, provider_reference: str, amount: Decimal) -> ProviderResponse:
        latency = 60
        self._record("capture", latency)
        return ProviderResponse(
            status="PENDING", provider_reference=provider_reference, latency_ms=latency
        )

    def settle(self, provider_reference: str, amount: Decimal) -> ProviderResponse:
        latency = 80
        self._record("settle", latency)
        return ProviderResponse(
            status="PENDING",
            provider_reference=provider_reference,
            latency_ms=latency,
            raw={"settlement": "awaiting_webhook"},
        )

    def refund(
        self, provider_reference: str, amount: Decimal, *, reason: str | None = None
    ) -> ProviderResponse:
        latency = 90
        self._record("refund", latency)
        return ProviderResponse(
            status="PENDING",
            provider_reference=self._reference("slow_ref"),
            latency_ms=latency,
            raw={"refunded": str(amount)},
        )

    def cancel(self, provider_reference: str) -> ProviderResponse:
        latency = 30
        self._record("cancel", latency)
        return ProviderResponse(status="PENDING", provider_reference=provider_reference, latency_ms=latency)


_ADAPTERS: dict[str, type[_BaseSimulatedAdapter]] = {
    FastSimulatedAdapter.code: FastSimulatedAdapter,
    SlowSimulatedAdapter.code: SlowSimulatedAdapter,
}


def adapter_for(config: ProviderConfig, settings: Settings | None = None) -> PaymentProviderAdapter:
    """Instantiate the adapter matching ``config.provider_kind``."""
    adapter_cls = _ADAPTERS.get(config.provider_kind) or _ADAPTERS.get(config.code)
    if adapter_cls is None:
        raise ProviderError(
            f"no adapter registered for provider kind {config.provider_kind}",
            code="provider_adapter_missing",
        )
    return adapter_cls(config, settings)  # type: ignore[return-value]


def load_provider_configs(session: Session, organization_id: uuid.UUID | None = None) -> list[ProviderConfig]:
    stmt = select(ProviderConfig).where(ProviderConfig.is_active.is_(True)).order_by(ProviderConfig.priority)
    configs = list(session.execute(stmt).scalars())
    return [c for c in configs if c.organization_id in (None, organization_id)]


def ensure_default_providers(session: Session, settings: Settings | None = None) -> list[ProviderConfig]:
    """Idempotently seed the two simulated providers."""
    settings = settings or get_settings()
    defaults = [
        {
            "code": "simulated_fast",
            "name": "Simulated Fast Provider",
            "provider_kind": FastSimulatedAdapter.code,
            "failure_rate": Decimal("0"),
            "latency_ms": 8,
            "webhook_secret": settings.webhook_secret_current,
            "priority": 10,
            "supports_partial_refund": True,
        },
        {
            "code": "simulated_slow",
            "name": "Simulated Slow Provider",
            "provider_kind": SlowSimulatedAdapter.code,
            "failure_rate": Decimal("0"),
            "latency_ms": 120,
            "webhook_secret": settings.webhook_secret_current,
            "priority": 20,
            "supports_partial_refund": True,
        },
    ]
    created: list[ProviderConfig] = []
    for spec in defaults:
        existing = session.execute(
            select(ProviderConfig).where(ProviderConfig.code == spec["code"])
        ).scalar_one_or_none()
        if existing is None:
            config = ProviderConfig(**spec, is_active=True)
            session.add(config)
            session.flush()
            created.append(config)
        else:
            created.append(existing)
    return created


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()

