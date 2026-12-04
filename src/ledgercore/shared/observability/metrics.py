"""Prometheus metric registry and HTTP instrumentation helpers."""

from __future__ import annotations

from typing import Any

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

__all__ = [
    "CONTENT_TYPE_LATEST",
    "REGISTRY",
    "metrics",
    "observe_http",
    "render_metrics",
]

#: A dedicated registry keeps tests deterministic and avoids duplicate
#: collectors when the app is re-imported.
REGISTRY = CollectorRegistry(auto_describe=True)


def _histogram(name: str, doc: str, *, buckets: tuple[float, ...], labels: tuple[str, ...] = ()) -> Histogram:
    return Histogram(name, doc, labels, buckets=buckets, registry=REGISTRY)


def _counter(name: str, doc: str, labels: tuple[str, ...] = ()) -> Counter:
    return Counter(name, doc, labels, registry=REGISTRY)


def _gauge(name: str, doc: str, labels: tuple[str, ...] = ()) -> Gauge:
    return Gauge(name, doc, labels, registry=REGISTRY)


class Metrics:
    """Central, typed access to every LEDGERCORE metric.

    No metric is allowed to carry account numbers, holder names or amounts:
    only bounded-cardinality labels (routes, statuses, outcomes, currencies).
    """

    def __init__(self) -> None:
        self.http_requests_total = _counter(
            "ledgercore_http_requests_total",
            "Total HTTP requests processed",
            ("method", "route", "status"),
        )
        self.http_request_duration = _histogram(
            "ledgercore_http_request_duration_seconds",
            "HTTP request latency",
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
            labels=("method", "route"),
        )
        self.http_errors_total = _counter(
            "ledgercore_http_errors_total",
            "HTTP responses with status >= 400",
            ("method", "route", "status"),
        )

        self.transactions_total = _counter(
            "ledgercore_transactions_total",
            "Financial transactions by terminal outcome",
            ("type", "status"),
        )
        self.transaction_duration = _histogram(
            "ledgercore_transaction_duration_seconds",
            "End-to-end transaction processing latency",
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
            labels=("type",),
        )
        self.journal_imbalance_total = _counter(
            "ledgercore_journal_imbalance_total",
            "Count of journals rejected because debits != credits (must stay 0)",
        )
        self.ledger_postings_total = _counter(
            "ledgercore_ledger_postings_total",
            "Journal postings committed",
            ("journal_type",),
        )

        self.payments_total = _counter(
            "ledgercore_payments_total",
            "Payment orders by state and provider",
            ("provider", "status"),
        )
        self.payment_provider_duration = _histogram(
            "ledgercore_payment_provider_duration_seconds",
            "Simulated provider call latency",
            buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
            labels=("provider", "operation"),
        )
        self.webhooks_total = _counter(
            "ledgercore_webhooks_total",
            "Webhook deliveries by verification/dedup outcome",
            ("provider", "outcome"),
        )

        self.reservations_expired_total = _counter(
            "ledgercore_reservations_expired_total",
            "Reservations expired by the sweeper",
        )
        self.reconciliation_items_total = _counter(
            "ledgercore_reconciliation_items_total",
            "Reconciliation items by result status",
            ("status",),
        )
        self.risk_assessments_total = _counter(
            "ledgercore_risk_assessments_total",
            "Risk assessments by level",
            ("level",),
        )

        self.outbox_published_total = _counter(
            "ledgercore_outbox_published_total",
            "Outbox events successfully dispatched",
            ("event_type",),
        )
        self.outbox_failures_total = _counter(
            "ledgercore_outbox_failures_total",
            "Outbox dispatch failures (retried)",
            ("event_type",),
        )
        self.outbox_dead_lettered_total = _counter(
            "ledgercore_outbox_dead_lettered_total",
            "Outbox events moved to the dead-letter queue",
            ("event_type",),
        )
        self.outbox_backlog = _gauge(
            "ledgercore_outbox_backlog",
            "Pending outbox events",
        )
        self.outbox_oldest_age = _gauge(
            "ledgercore_outbox_oldest_pending_age_seconds",
            "Age of the oldest pending outbox event",
        )
        self.worker_runs_total = _counter(
            "ledgercore_worker_runs_total",
            "Background worker executions",
            ("worker", "outcome"),
        )
        self.worker_failures_total = _counter(
            "ledgercore_worker_failures_total",
            "Background worker failures",
            ("worker",),
        )
        self.worker_duration = _histogram(
            "ledgercore_worker_duration_seconds",
            "Background worker execution time",
            buckets=(0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 15.0, 60.0),
            labels=("worker",),
        )

        # ------------------------------------------------- financial intelligence
        # Kept intentionally separate from core metrics (ADR-016). Labels are
        # bounded and never carry account ids, amounts or user identifiers.
        self.ai_inference_total = _counter(
            "ledgercore_ai_inference_total",
            "AI inference attempts by model and outcome",
            ("model", "outcome"),
        )
        self.ai_inference_duration = _histogram(
            "ledgercore_ai_inference_duration_seconds",
            "AI inference latency",
            buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
            labels=("model",),
        )
        self.ai_inference_errors_total = _counter(
            "ledgercore_ai_inference_errors_total",
            "AI inference failures (degraded to rules-only)",
            ("model",),
        )
        self.ai_model_predictions_total = _counter(
            "ledgercore_ai_model_predictions_total",
            "Model predictions by risk category",
            ("model", "category"),
        )
        self.ai_model_version_active = _gauge(
            "ledgercore_ai_model_version_active",
            "Active serving version per model",
            ("model",),
        )
        self.ai_alerts_generated_total = _counter(
            "ledgercore_ai_alerts_generated_total",
            "Risk alerts generated by severity",
            ("severity",),
        )
        self.ai_reconciliation_candidates_total = _counter(
            "ledgercore_ai_reconciliation_candidates_total",
            "Reconciliation candidates suggested by confidence",
            ("confidence",),
        )
        self.ai_copilot_requests_total = _counter(
            "ledgercore_ai_copilot_requests_total",
            "Copilot requests by outcome",
            ("outcome",),
        )
        self.ai_copilot_tool_calls_total = _counter(
            "ledgercore_ai_copilot_tool_calls_total",
            "Copilot tool invocations by tool and outcome",
            ("tool", "outcome"),
        )
        self.ai_model_drift_events_total = _counter(
            "ledgercore_ai_model_drift_events_total",
            "Drift events detected by kind",
            ("kind", "significant"),
        )
        self.ai_worker_queue_depth = _gauge(
            "ledgercore_ai_worker_queue_depth",
            "Pending AI events awaiting processing",
        )
        self.ai_worker_processed_total = _counter(
            "ledgercore_ai_worker_processed_total",
            "AI events processed by outcome",
            ("outcome",),
        )
        self.ai_forecast_generated_total = _counter(
            "ledgercore_ai_forecast_generated_total",
            "Forecasts generated by indicator",
            ("indicator",),
        )
        self.ai_retention_deleted_total = _counter(
            "ledgercore_ai_retention_deleted_total",
            "Rows deleted by the AI retention job, by table",
            ("table",),
        )

        self.idempotency_replays_total = _counter(
            "ledgercore_idempotency_replays_total",
            "Requests served from a stored idempotent response",
            ("route",),
        )
        self.idempotency_conflicts_total = _counter(
            "ledgercore_idempotency_conflicts_total",
            "Idempotency key reuse with a different payload",
            ("route",),
        )
        self.db_healthy = _gauge("ledgercore_database_up", "1 when PostgreSQL responds")
        self.redis_healthy = _gauge("ledgercore_redis_up", "1 when Redis responds")
        self.app_info = _gauge("ledgercore_app_info", "Static build information", ("version", "environment"))
        self.app_info.labels(version=_version(), environment="runtime").set(1)

    def observe_http(self, method: str, route: str, status: int, duration: float) -> None:
        self.http_requests_total.labels(method=method, route=route, status=str(status)).inc()
        self.http_request_duration.labels(method=method, route=route).observe(duration)
        if status >= 400:
            self.http_errors_total.labels(method=method, route=route, status=str(status)).inc()


def _version() -> str:
    from ledgercore import __version__

    return __version__


metrics = Metrics()


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def observe_http(method: str, route: str, status: int, duration: float) -> None:
    metrics.observe_http(method, route, status, duration)


def set_dependency_health(*, database: bool | None = None, redis: bool | None = None) -> None:
    if database is not None:
        metrics.db_healthy.set(1 if database else 0)
    if redis is not None:
        metrics.redis_healthy.set(1 if redis else 0)


def snapshot() -> dict[str, Any]:  # pragma: no cover - debugging helper
    return {family.name: family.type for family in REGISTRY.collect()}
