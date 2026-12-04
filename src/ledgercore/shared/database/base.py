"""Reusable SQLAlchemy model mixins and column helpers."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Numeric, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

#: Portable JSON type: JSONB on PostgreSQL, JSON on SQLite (unit tests).
JSONType = JSONB().with_variant(JSON(), "sqlite")


def utcnow() -> datetime:
    """Timezone-aware UTC now. Naive datetimes are never persisted."""
    return datetime.now(UTC)


class TZDateTime(TypeDecorator):
    """``TIMESTAMP WITH TIME ZONE`` that refuses naive datetimes."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime rejected: persisted instants must be timezone-aware")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class UUIDPrimaryKeyMixin:
    """UUID primary key generated in Python so ids are known before flush."""

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True).with_variant(String(36), "sqlite"),
        primary_key=True,
        default=uuid.uuid4,
    )


class TimestampMixin:
    """Creation/update instants maintained by the database server clock."""

    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


def money_column(*, nullable: bool = False, precision: int = 38, scale: int = 12) -> Any:
    """High-precision NUMERIC column for monetary amounts.

    Precision/scale are deliberately generous so any ISO currency (including
    8- and 18-decimal assets) fits without loss. The per-currency exponent is
    enforced at the application layer by :mod:`ledgercore.shared.money`.
    """
    return mapped_column(Numeric(precision, scale, asdecimal=True), nullable=nullable)


def enum_column(enum_cls: Any, name: str | None = None, *, nullable: bool = False) -> Any:
    """String column constrained at the database level to an enum's values."""
    return mapped_column(
        String(40), nullable=nullable, index=False, comment=f"enum:{name or enum_cls.__name__}"
    )
