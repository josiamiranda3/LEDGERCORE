"""LEDGERCORE application factory.

Wiring order matters:

1. structured logging (so everything after it is observable),
2. request context / correlation ids,
3. rate limiting,
4. metrics,
5. exception handlers (one canonical error envelope),
6. routers under ``/api/v1``.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from ledgercore import __version__
from ledgercore.api.errors import register_exception_handlers
from ledgercore.api.routers import routers
from ledgercore.config import Settings, get_settings
from ledgercore.shared.database import build_engine, check_database, configure_database
from ledgercore.shared.observability import (
    CONTENT_TYPE_LATEST,
    RequestContextMiddleware,
    configure_logging,
    get_logger,
)
from ledgercore.shared.observability.metrics import metrics, render_metrics

logger = get_logger("app")


class MetricsMiddleware(BaseHTTPMiddleware):
    """Record request count, latency and error rate with bounded label cardinality."""

    async def dispatch(self, request: Request, call_next) -> Response:
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            route = _route_template(request)
            metrics.observe_http(request.method, route, 500, time.perf_counter() - started)
            raise
        duration = time.perf_counter() - started
        metrics.observe_http(request.method, _route_template(request), response.status_code, duration)
        return response


def _route_template(request: Request) -> str:
    """Use the matched route path, never the raw URL (avoids unbounded labels)."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path or "unmatched"


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Token-bucket rate limiting backed by Redis, with a safe local fallback.

    Redis is used for cross-process coordination. If Redis is unavailable the
    limiter degrades to a per-process window instead of failing requests: rate
    limiting protects availability, so it must never itself become an outage.
    """

    def __init__(self, app: Any, settings: Settings) -> None:
        super().__init__(app)
        self.settings = settings
        self._redis = None
        self._local: dict[str, list[float]] = {}
        if settings.rate_limit_enabled and settings.redis_enabled:
            try:
                import redis

                self._redis = redis.Redis.from_url(
                    settings.redis_url,
                    socket_timeout=settings.redis_socket_timeout_seconds,
                    socket_connect_timeout=settings.redis_socket_timeout_seconds,
                    decode_responses=True,
                )
                self._redis.ping()
            except Exception:
                logger.warning("rate_limit.redis_unavailable_falling_back_to_local")
                self._redis = None

    def _client_key(self, request: Request) -> str:
        forwarded = request.headers.get("x-forwarded-for")
        ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "unknown")
        return f"rl:{ip}:{request.url.path}"

    async def dispatch(self, request: Request, call_next) -> Response:
        if not self.settings.rate_limit_enabled:
            return await call_next(request)
        if request.url.path in ("/health", "/ready", "/metrics", "/api/v1/admin/health", "/api/v1/admin/ready", "/api/v1/admin/metrics"):
            return await call_next(request)

        limit = (
            self.settings.rate_limit_auth_per_minute
            if request.url.path.startswith(("/api/v1/auth/login", "/api/v1/auth/register", "/api/v1/auth/refresh"))
            else self.settings.rate_limit_default_per_minute
        )
        key = self._client_key(request)
        allowed, remaining = self._consume(key, limit)
        if not allowed:
            from ledgercore.shared.exceptions import error_payload

            return Response(
                status_code=429,
                content=__import__("json").dumps(
                    error_payload("rate_limited", "too many requests; retry later")
                ),
                media_type="application/json",
                headers={"Retry-After": "60", "X-RateLimit-Limit": str(limit)},
            )
        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(max(0, remaining))
        return response

    def _consume(self, key: str, limit: int) -> tuple[bool, int]:
        if self._redis is not None:
            try:
                pipe = self._redis.pipeline()
                pipe.incr(key)
                pipe.expire(key, 60, nx=True)
                count, _ = pipe.execute()
                return int(count) <= limit, limit - int(count)
            except Exception:
                self._redis = None
        now = time.time()
        window = [t for t in self._local.get(key, []) if now - t < 60]
        window.append(now)
        self._local[key] = window
        return len(window) <= limit, limit - len(window)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings)
    logger.info(
        "app.starting",
        version=__version__,
        environment=settings.environment,
        functional_currency=settings.functional_currency,
    )
    engine = build_engine(settings)
    # Do not clobber an engine that was injected by a test harness or a worker:
    # the application must run on whatever database it was handed.
    from ledgercore.shared.database import has_configured_engine

    if not has_configured_engine():
        configure_database(engine)
    else:
        from ledgercore.shared.database import get_engine

        engine = get_engine()
    ok, detail = check_database(engine)
    if ok:
        logger.info("app.database_ready")
        if settings.bootstrap_demo_data:
            from ledgercore.bootstrap import bootstrap_demo_tenant, bootstrap_reference_data
            from ledgercore.shared.database import session_scope

            try:
                with session_scope() as session:
                    bootstrap_reference_data(session, settings)
                    bootstrap_demo_tenant(session, settings=settings)
                logger.info("app.demo_data_bootstrapped")
            except Exception as exc:
                logger.warning("app.demo_bootstrap_failed", error=str(exc)[:300])
    else:
        logger.error("app.database_unavailable", detail=detail)

    from ledgercore.shared.observability.tracing import configure_tracing

    configure_tracing(app, settings)

    app.state.ready = True
    yield

    logger.info("app.stopping")
    app.state.ready = False
    engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)

    app = FastAPI(
        title="LEDGERCORE — Financial Transaction & Core Banking Engine",
        description=(
            "A simulated financial core: double-entry ledger, multi-currency "
            "transactions, payments, reconciliation, risk and analytics.\n\n"
            "**This system moves no real money and makes no regulatory claim.** "
            "Every provider integration is a local simulation.\n\n"
            "## Guarantees\n"
            "* Every posted journal satisfies `sum(debits) == sum(credits)`, enforced "
            "in the service layer and re-verified by a database CHECK constraint.\n"
            "* Money is `Decimal`/`NUMERIC` end to end; floats never touch an amount.\n"
            "* Financial mutations run in a single PostgreSQL transaction.\n"
            "* `Idempotency-Key` makes retries safe.\n"
            "* Multi-tenancy is enforced from the token, never from the payload."
        ),
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
        contact={"name": "LEDGERCORE Engineering"},
        license_info={"name": "MIT"},
    )

    app.add_middleware(MetricsMiddleware)
    app.add_middleware(RateLimitMiddleware, settings=settings)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"] if settings.environment == "local" else [],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestContextMiddleware, settings=settings)

    register_exception_handlers(app)

    # Make the injected settings authoritative for every request-scoped
    # dependency, so a test or worker can build an app with its own
    # configuration without mutating global state.
    app.dependency_overrides[get_settings] = lambda: settings

    for router in routers():
        app.include_router(router, prefix=settings.api_v1_prefix)

    from ledgercore.api.routers.payments import webhook_router

    app.include_router(webhook_router, prefix=settings.api_v1_prefix)

    @app.get("/health", tags=["Administration"], summary="Liveness probe")
    def root_health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/ready", tags=["Administration"], summary="Readiness probe")
    def root_ready(response: Response) -> dict[str, Any]:
        from ledgercore.shared.database import get_session_factory

        session = get_session_factory()()
        try:
            from ledgercore.modules.administration.service import AdministrationService

            ok, detail = AdministrationService(session, settings).readiness()
            if not ok:
                response.status_code = 503
            return detail
        finally:
            session.close()

    @app.get("/metrics", tags=["Administration"], summary="Prometheus metrics")
    def root_metrics() -> Response:
        payload, _content_type = render_metrics()
        return Response(content=payload, media_type=CONTENT_TYPE_LATEST)

    @app.get("/", include_in_schema=False)
    def root() -> dict[str, str]:
        return {
            "name": "LEDGERCORE",
            "version": __version__,
            "docs": "/docs",
            "api": settings.api_v1_prefix,
            "disclaimer": "Simulation only. No real money is moved.",
        }

    return app


app = create_app()
