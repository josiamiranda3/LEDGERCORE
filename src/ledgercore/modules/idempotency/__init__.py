"""Idempotency engine.

Guarantees (ADR-005):

1. Same key + same fingerprint ⇒ the stored response is replayed; the
   operation is **not** executed twice.
2. Same key + different fingerprint ⇒ ``409 idempotency_key_reused``.
3. Two concurrent requests with the same key ⇒ exactly one executes. The
   second either waits for the in-flight one (lock) or receives
   ``409 idempotency_request_in_progress`` when it holds the lock.
4. A failure before commit leaves no completed operation and the key is
   released for retry.
5. A failure after commit means the record is committed with the response, so
   a retry replays the stored result instead of repeating the effect.

The record lives in PostgreSQL, in the *same* database as the financial data:
Redis is a performance aid only and is never the integrity guarantee.
"""

from __future__ import annotations

from ledgercore.modules.idempotency.models import IdempotencyRecord, IdempotencyStatus
from ledgercore.modules.idempotency.service import (
    IdempotencyEngine,
    IdempotentResult,
    fingerprint_payload,
)

__all__ = [
    "IdempotencyEngine",
    "IdempotencyRecord",
    "IdempotencyStatus",
    "IdempotentResult",
    "fingerprint_payload",
]
