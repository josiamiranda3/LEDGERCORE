"""OpenTelemetry tracing bootstrap (opt-in via ``LEDGERCORE_OTEL_ENABLED``)."""

from __future__ import annotations

from typing import Any

from ledgercore.config import Settings, get_settings
from ledgercore.shared.observability.logging import get_logger

_TRACER_READY = False


def configure_tracing(app: Any, settings: Settings | None = None) -> bool:
    """Attach OTLP tracing + FastAPI/SQLAlchemy instrumentation.

    Returns ``True`` when tracing is active. Tracing is strictly optional:
    a missing collector must never prevent the API from starting.
    """
    global _TRACER_READY
    settings = settings or get_settings()
    if not settings.otel_enabled:
        return False

    logger = get_logger("observability.tracing")
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        resource = Resource.create(
            {
                "service.name": settings.otel_service_name,
                "service.version": __import__("ledgercore").__version__,
                "deployment.environment": settings.environment,
            }
        )
        provider = TracerProvider(resource=resource)
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=settings.otel_endpoint, insecure=True))
        )
        trace.set_tracer_provider(provider)
        FastAPIInstrumentor.instrument_app(app, excluded_urls="health,metrics,ready")
        from ledgercore.shared.database import get_engine

        SQLAlchemyInstrumentor().instrument(engine=get_engine())
        _TRACER_READY = True
        logger.info("tracing.enabled", endpoint=settings.otel_endpoint)
        return True
    except Exception as exc:
        logger.warning("tracing.unavailable", error=f"{type(exc).__name__}: {exc}")
        return False


def tracer_ready() -> bool:
    return _TRACER_READY

