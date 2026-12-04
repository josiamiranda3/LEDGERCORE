"""Request identity, correlation and clock helpers."""

from __future__ import annotations

import contextvars
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
_correlation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "correlation_id", default=None
)
_actor_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("actor_id", default=None)


def new_id() -> str:
    return str(uuid.uuid4())


def set_request_context(
    *,
    request_id: str | None = None,
    correlation_id: str | None = None,
    actor_id: str | None = None,
) -> None:
    if request_id:
        _request_id.set(request_id)
    if correlation_id:
        _correlation_id.set(correlation_id)
    if actor_id:
        _actor_id.set(actor_id)


def get_request_id() -> str | None:
    return _request_id.get()


def get_correlation_id() -> str | None:
    return _correlation_id.get()


def get_actor_id() -> str | None:
    return _actor_id.get()


@contextmanager
def correlation_scope(correlation_id: str | None = None) -> Iterator[str]:
    """Bind a correlation id for the duration of a background unit of work."""
    value = correlation_id or new_id()
    token = _correlation_id.set(value)
    try:
        yield value
    finally:
        _correlation_id.reset(token)


def utcnow() -> datetime:
    return datetime.now(UTC)
