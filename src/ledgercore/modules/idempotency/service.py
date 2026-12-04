"""Idempotency engine implementation."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, TypeVar

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.idempotency.models import IdempotencyRecord, IdempotencyStatus
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.exceptions import ConflictError, DomainError, IdempotencyConflictError
from ledgercore.shared.observability.metrics import metrics

T = TypeVar("T")

#: Maximum length of the ``Idempotency-Key`` header we accept.
MAX_KEY_LENGTH = 180


def fingerprint_payload(payload: Any) -> str:
    """Stable SHA-256 of a request payload (order-insensitive for mappings)."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class IdempotentResult:
    """Outcome of an idempotent execution."""

    record: IdempotencyRecord
    replayed: bool
    response_status: int | None
    response_body: dict[str, Any] | None
    resource_id: uuid.UUID | None


class IdempotencyEngine:
    """Claim-execute-store protocol over PostgreSQL."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ------------------------------------------------------------------ claim
    def begin(
        self,
        *,
        scope: str,
        key: str,
        payload: Any,
        organization_id: uuid.UUID | None = None,
        actor_id: uuid.UUID | None = None,
        request_method: str | None = None,
        request_path: str | None = None,
    ) -> tuple[IdempotencyRecord, bool]:
        """Claim ``key`` for execution.

        Returns ``(record, claimed)``. ``claimed`` is ``False`` when the caller
        must replay ``record`` instead of executing the operation.
        Raises :class:`IdempotencyConflictError` when the key was reused with a
        different payload.
        """
        if not key or not key.strip():
            raise ConflictError("idempotency key must not be empty", code="idempotency_key_missing")
        key = key.strip()
        if len(key) > MAX_KEY_LENGTH:
            raise ConflictError(
                f"idempotency key exceeds {MAX_KEY_LENGTH} characters",
                code="idempotency_key_too_long",
            )

        fingerprint = fingerprint_payload(payload)
        now = utcnow()
        expires_at = now + timedelta(hours=self.settings.idempotency_ttl_hours)

        existing = self._get_for_update(scope, key)
        if existing is None:
            record = IdempotencyRecord(
                scope=scope,
                key=key,
                organization_id=organization_id,
                actor_id=actor_id,
                request_fingerprint=fingerprint,
                request_method=request_method,
                request_path=request_path,
                status=IdempotencyStatus.IN_PROGRESS.value,
                attempts=1,
                expires_at=expires_at,
            )
            try:
                with self.session.begin_nested():
                    self.session.add(record)
                    self.session.flush()
                return record, True
            except IntegrityError:
                # A concurrent request inserted the same key first: fall back
                # to the read path below and evaluate its state.
                existing = self._get_for_update(scope, key)

        assert existing is not None
        if existing.request_fingerprint != fingerprint:
            metrics.idempotency_conflicts_total.labels(route=scope).inc()
            raise IdempotencyConflictError(
                "this Idempotency-Key was already used with a different payload",
                details={
                    "scope": scope,
                    "existing_fingerprint": existing.request_fingerprint,
                    "request_fingerprint": fingerprint,
                },
            )

        if existing.status == IdempotencyStatus.COMPLETED.value:
            metrics.idempotency_replays_total.labels(route=scope).inc()
            return existing, False

        if existing.status == IdempotencyStatus.FAILED.value:
            # A previous attempt failed before commit: the key is reusable.
            existing.status = IdempotencyStatus.IN_PROGRESS.value
            existing.attempts += 1
            existing.error_code = None
            existing.error_message = None
            existing.expires_at = expires_at
            self.session.flush()
            return existing, True

        # IN_PROGRESS and still locked by another transaction: we only reach
        # this branch when that transaction committed without completing.
        raise ConflictError(
            "a request with this Idempotency-Key is currently being processed",
            code="idempotency_request_in_progress",
            details={"scope": scope},
        )

    def _get_for_update(self, scope: str, key: str) -> IdempotencyRecord | None:
        stmt = (
            select(IdempotencyRecord)
            .where(IdempotencyRecord.scope == scope, IdempotencyRecord.key == key)
            .with_for_update()
        )
        return self.session.execute(stmt).scalar_one_or_none()

    # -------------------------------------------------------------- complete
    def complete(
        self,
        record: IdempotencyRecord,
        *,
        response_status: int,
        response_body: dict[str, Any] | None,
        resource_type: str | None = None,
        resource_id: uuid.UUID | None = None,
        response_headers: dict[str, Any] | None = None,
    ) -> IdempotencyRecord:
        record.status = IdempotencyStatus.COMPLETED.value
        record.response_status = response_status
        record.response_body = response_body
        record.response_headers = response_headers
        record.resource_type = resource_type
        record.resource_id = resource_id
        record.completed_at = utcnow()
        self.session.flush()
        return record

    def fail(self, record: IdempotencyRecord, error: Exception) -> IdempotencyRecord:
        record.status = IdempotencyStatus.FAILED.value
        if isinstance(error, DomainError):
            record.error_code = error.code
            record.error_message = error.message
        else:
            record.error_code = type(error).__name__
            record.error_message = str(error)[:1000]
        self.session.flush()
        return record

    # -------------------------------------------------------------- helpers
    def get(self, scope: str, key: str) -> IdempotencyRecord | None:
        return self.session.execute(
            select(IdempotencyRecord).where(
                IdempotencyRecord.scope == scope, IdempotencyRecord.key == key
            )
        ).scalar_one_or_none()

    def purge_expired(self, limit: int = 500) -> int:
        """Delete expired records. Called by the maintenance worker."""
        stmt = (
            select(IdempotencyRecord.id)
            .where(IdempotencyRecord.expires_at < utcnow())
            .limit(limit)
        )
        ids = list(self.session.execute(stmt).scalars())
        if not ids:
            return 0
        self.session.execute(delete(IdempotencyRecord).where(IdempotencyRecord.id.in_(ids)))
        self.session.flush()
        return len(ids)

    def execute(
        self,
        *,
        scope: str,
        key: str,
        payload: Any,
        operation: Callable[[], tuple[int, dict[str, Any] | None, uuid.UUID | None]],
        organization_id: uuid.UUID | None = None,
        actor_id: uuid.UUID | None = None,
        request_method: str | None = None,
        request_path: str | None = None,
    ) -> IdempotentResult:
        """Run ``operation`` at most once for ``key``.

        ``operation`` returns ``(http_status, body, resource_id)``. It must
        perform its own ``flush`` but must **not** commit: the caller commits
        so that the idempotency record and the business effect commit together.
        """
        record, claimed = self.begin(
            scope=scope,
            key=key,
            payload=payload,
            organization_id=organization_id,
            actor_id=actor_id,
            request_method=request_method,
            request_path=request_path,
        )
        if not claimed:
            return IdempotentResult(
                record=record,
                replayed=True,
                response_status=record.response_status,
                response_body=record.response_body,
                resource_id=record.resource_id,
            )
        try:
            status, body, resource_id = operation()
        except Exception as exc:
            self.fail(record, exc)
            raise
        self.complete(
            record,
            response_status=status,
            response_body=body,
            resource_id=resource_id,
        )
        return IdempotentResult(
            record=record,
            replayed=False,
            response_status=status,
            response_body=body,
            resource_id=resource_id,
        )
