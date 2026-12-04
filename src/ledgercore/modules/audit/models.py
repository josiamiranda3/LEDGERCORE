"""Audit log persistence with tamper-evident chaining."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, Index, String
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from ledgercore.shared.database.base import JSONType, TZDateTime
from ledgercore.shared.database.orm import Base


class AuditLog(Base):
    """An immutable audit record.

    ``entry_hash`` = SHA-256 over the canonical record content plus
    ``previous_hash``, forming a per-organization hash chain: altering or
    removing any historical row breaks verification for every later row.
    """

    __tablename__ = "audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    sequence: Mapped[int] = mapped_column(nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True, index=True)
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False, default="USER")
    action: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    resource_type: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False, default="SUCCESS")
    before_state: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    after_state: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    justification: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    origin: Mapped[str | None] = mapped_column(String(120), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(400), nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column("metadata", JSONType, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)
    previous_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entry_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        CheckConstraint("sequence > 0", name="audit_sequence_positive"),
        CheckConstraint("actor_type IN ('USER','SYSTEM','SERVICE','EXTERNAL')", name="audit_actor_type_valid"),
        CheckConstraint("outcome IN ('SUCCESS','FAILURE','DENIED')", name="audit_outcome_valid"),
        Index("ix_audit_org_time", "organization_id", "occurred_at"),
        Index("ix_audit_resource", "resource_type", "resource_id"),
    )
