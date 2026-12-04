"""Exception handlers producing one canonical error envelope."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError, IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

from ledgercore.shared.context import get_request_id
from ledgercore.shared.exceptions import DomainError, error_payload
from ledgercore.shared.observability.logging import get_logger

logger = get_logger("api.errors")

#: Map well-known PostgreSQL SQLSTATE codes onto domain-ish HTTP responses.
_PG_SQLSTATE_MAP: dict[str, tuple[int, str, str]] = {
    "23505": (status.HTTP_409_CONFLICT, "unique_violation", "a record with these values already exists"),
    "23503": (status.HTTP_409_CONFLICT, "foreign_key_violation", "the record references a missing row"),
    "23514": (status.HTTP_422_UNPROCESSABLE_ENTITY, "check_violation", "a database constraint rejected the value"),
    "40001": (status.HTTP_409_CONFLICT, "serialization_failure", "concurrent update conflict; retry the request"),
    "40P01": (status.HTTP_409_CONFLICT, "deadlock_detected", "deadlock detected; retry the request"),
    "57014": (status.HTTP_504_GATEWAY_TIMEOUT, "statement_timeout", "the database statement timed out"),
    "55P03": (status.HTTP_409_CONFLICT, "lock_not_available", "the resource is locked by another transaction"),
}


def _envelope(
    status_code: int,
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=error_payload(code, message, details=details, request_id=get_request_id()),
        headers=headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(DomainError)
    async def _domain_error(_request: Request, exc: DomainError) -> JSONResponse:
        if exc.status_code >= 500:
            logger.error("api.domain_error", code=exc.code, message=exc.message)
        else:
            logger.info("api.domain_error", code=exc.code, message=exc.message)
        return _envelope(exc.status_code, exc.code, exc.message, details=exc.details)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return _envelope(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "request_validation_error",
            "the request payload or query parameters are invalid",
            details={"errors": [_clean_error(e) for e in exc.errors()][:20]},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _envelope(
            exc.status_code,
            f"http_{exc.status_code}",
            str(exc.detail),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(IntegrityError)
    async def _integrity_error(_request: Request, exc: IntegrityError) -> JSONResponse:
        code = _sqlstate(exc)
        if code in _PG_SQLSTATE_MAP:
            status_code, error_code, message = _PG_SQLSTATE_MAP[code]
            return _envelope(status_code, error_code, message, details={"sqlstate": code})
        logger.warning("api.integrity_error", sqlstate=code)
        return _envelope(
            status.HTTP_409_CONFLICT,
            "integrity_error",
            "the operation violated a database constraint",
        )

    @app.exception_handler(DBAPIError)
    async def _db_error(_request: Request, exc: DBAPIError) -> JSONResponse:
        code = _sqlstate(exc)
        if code in _PG_SQLSTATE_MAP:
            status_code, error_code, message = _PG_SQLSTATE_MAP[code]
            return _envelope(status_code, error_code, message, details={"sqlstate": code})
        logger.error("api.database_error", error=str(exc)[:500])
        return _envelope(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "database_unavailable",
            "the database is temporarily unavailable",
        )

    @app.exception_handler(Exception)
    async def _unhandled(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("api.unhandled_exception", error_type=type(exc).__name__)
        # Never leak internals: the correlation id lets operators find the trace.
        return _envelope(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "internal_error",
            "an unexpected error occurred; quote the request id when reporting it",
        )


def _sqlstate(exc: Exception) -> str:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", "") or ""


def _clean_error(error: dict[str, Any]) -> dict[str, Any]:
    return {
        "loc": [str(part) for part in error.get("loc", [])],
        "msg": error.get("msg"),
        "type": error.get("type"),
    }
