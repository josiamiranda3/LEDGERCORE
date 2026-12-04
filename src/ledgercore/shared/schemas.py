"""Shared Pydantic schemas: pagination, envelopes and money serialization."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_serializer

T = TypeVar("T")


class APIModel(BaseModel):
    """Base for every response model: ORM-friendly and JSON-stable."""

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class MoneyOut(APIModel):
    """A monetary amount serialized as a decimal *string*.

    Floats are never used on the wire: ``"1234.56"`` cannot lose precision the
    way ``1234.56`` (a binary float) can.
    """

    amount: Decimal
    currency: str

    @field_serializer("amount")
    def _serialize_amount(self, value: Decimal) -> str:
        return f"{value:f}"


class ErrorDetail(APIModel):
    code: str
    message: str
    details: dict[str, Any] | None = None


class ErrorResponse(APIModel):
    error: ErrorDetail
    request_id: str | None = None


class PageMeta(APIModel):
    total: int
    page: int
    page_size: int
    pages: int
    has_next: bool


class PageResponse(APIModel, Generic[T]):
    items: list[T]
    meta: PageMeta


class PaginationParams(BaseModel):
    page: int = Field(default=1, ge=1, description="1-based page number")
    page_size: int = Field(default=25, ge=1, le=200, description="Items per page")

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size

    @property
    def limit(self) -> int:
        return self.page_size


class DateRangeParams(BaseModel):
    date_from: datetime | None = Field(default=None, description="Inclusive lower bound (ISO-8601)")
    date_to: datetime | None = Field(default=None, description="Inclusive upper bound (ISO-8601)")


class MessageResponse(APIModel):
    message: str
    detail: dict[str, Any] | None = None


def page_meta(total: int, page: int, page_size: int) -> PageMeta:
    pages = (total + page_size - 1) // page_size if page_size else 0
    return PageMeta(
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
        has_next=page * page_size < total,
    )
