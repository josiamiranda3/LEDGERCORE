"""Four-eyes approval for sensitive AI decisions.

Scope, deliberately narrow:

* **Model activation** — promoting an artefact to serving.
* **Alert disposition** — closing a HIGH/CRITICAL alert as confirmed or dismissed.

Both are *governance* decisions about the AI layer. Neither can authorize a
financial action: activating a model makes it produce advisory scores, and
disposing an alert records a human judgement. There is no code path from an
approval to a journal, a balance or a payment.

Design notes:

* The requester and approver are always distinct principals. Self-approval is
  rejected at the service layer and by a database CHECK constraint.
* State transitions are guarded: a request cannot be approved twice, and an
  expired or rejected request cannot be approved at all.
* Every transition is recorded with actor and timestamp, and writes an audit row.

Why this is justified: the previous audit identified that a single principal
could train, validate, approve and activate a model. That is a real governance
gap in a system whose entire premise is that no single actor controls an
irreversible outcome.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings
from ledgercore.modules.intelligence.models import (
    AIModelVersion,
    AIRiskAlert,
    ApprovalRequest,
    ApprovalStatus,
)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.exceptions import ConflictError, NotFoundError, ValidationError
from ledgercore.shared.observability.logging import get_logger

logger = get_logger("intelligence.approvals")


class ApprovalAction(StrEnum):
    """The vocabulary of approvable actions.

    Kept small on purpose: each entry is a distinct governance decision with its
    own precondition and its own effect. A generic "approve anything" action would
    defeat the purpose of the control.
    """

    ACTIVATE_MODEL_VERSION = "ACTIVATE_MODEL_VERSION"
    DISPOSE_RISK_ALERT = "DISPOSE_RISK_ALERT"


#: Which resource type each action operates on.
ACTION_RESOURCE: dict[ApprovalAction, str] = {
    ApprovalAction.ACTIVATE_MODEL_VERSION: "ai_model_version",
    ApprovalAction.DISPOSE_RISK_ALERT: "ai_risk_alert",
}

#: Actions that require two distinct principals. Every action here does: that is
#: the entire point of the mechanism.
DUAL_CONTROL_ACTIONS: frozenset[ApprovalAction] = frozenset(ApprovalAction)


@dataclass
class ApprovalOutcome:
    request_id: uuid.UUID
    action: str
    status: str
    requested_by: uuid.UUID
    approved_by: uuid.UUID | None
    executed: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "request_id": str(self.request_id),
            "action": self.action,
            "status": self.status,
            "requested_by": str(self.requested_by),
            "approved_by": str(self.approved_by) if self.approved_by else None,
            "executed": self.executed,
            "detail": self.detail,
        }


class ApprovalService:
    """Creates, inspects, approves and rejects four-eyes requests."""

    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    # ---------------------------------------------------------------- create
    def request(
        self,
        *,
        organization_id: uuid.UUID,
        action: ApprovalAction,
        resource_type: str,
        resource_id: uuid.UUID,
        requested_by: uuid.UUID,
        justification: str,
        ttl_hours: int | None = None,
    ) -> ApprovalRequest:
        if len(justification.strip()) < 10:
            raise ValidationError(
                "a justification of at least 10 characters is required",
                code="approval_justification_required",
            )
        expected_resource = ACTION_RESOURCE.get(action)
        if expected_resource is None:
            raise ValidationError(
                f"unsupported approval action: {action}", code="approval_action_unsupported"
            )
        if resource_type != expected_resource:
            raise ValidationError(
                f"action {action} requires resource_type={expected_resource}, "
                f"got {resource_type}",
                code="approval_resource_mismatch",
            )

        # The resource must exist and belong to the tenant.
        self._load_resource(organization_id, action, resource_id)

        existing = self.session.execute(
            select(ApprovalRequest).where(
                ApprovalRequest.organization_id == organization_id,
                ApprovalRequest.action == action.value,
                ApprovalRequest.resource_id == resource_id,
                ApprovalRequest.status == ApprovalStatus.PENDING.value,
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise ConflictError(
                f"a pending approval already exists for this {action.value}",
                code="approval_already_pending",
                details={"request_id": str(existing.id)},
            )

        now = utcnow()
        record = ApprovalRequest(
            organization_id=organization_id,
            action=action.value,
            resource_type=resource_type,
            resource_id=resource_id,
            status=ApprovalStatus.PENDING.value,
            requested_by=requested_by,
            justification=justification.strip()[:1000],
            requested_at=now,
            expires_at=now + timedelta(hours=ttl_hours or self.settings.ai_approval_ttl_hours),
        )
        self.session.add(record)
        self.session.flush()
        logger.info(
            "intelligence.approval_requested",
            action=action.value,
            request_id=str(record.id),
            requested_by=str(requested_by),
        )
        return record

    # ---------------------------------------------------------------- decide
    def approve(
        self,
        *,
        organization_id: uuid.UUID,
        request_id: uuid.UUID,
        approved_by: uuid.UUID,
        note: str,
        execute: bool = True,
    ) -> ApprovalOutcome:
        record = self._load_request(organization_id, request_id)

        # --- four-eyes enforcement -----------------------------------------
        if record.requested_by == approved_by:
            raise ValidationError(
                "the requester cannot approve their own request",
                code="approval_self_approval_forbidden",
            )
        if record.status != ApprovalStatus.PENDING.value:
            raise ConflictError(
                f"request is {record.status}, only PENDING can be approved",
                code="approval_invalid_state",
                details={"status": record.status},
            )
        if record.expires_at is not None and record.expires_at <= utcnow():
            record.status = ApprovalStatus.EXPIRED.value
            self.session.flush()
            raise ConflictError(
                "the approval request has expired", code="approval_expired"
            )

        action = ApprovalAction(record.action)
        executed = False
        detail = "approved; action not executed"

        if execute:
            executed, detail = self._execute(organization_id, action, record)

        record.status = ApprovalStatus.APPROVED.value
        record.approved_by = approved_by
        record.decided_at = utcnow()
        record.decision_note = note.strip()[:1000] if note else None
        self.session.flush()

        self._audit(
            organization_id=organization_id,
            action="ai.approval_granted",
            record=record,
            actor_id=approved_by,
            note=note,
        )
        logger.info(
            "intelligence.approval_granted",
            action=record.action,
            request_id=str(record.id),
            approved_by=str(approved_by),
            executed=executed,
        )
        return ApprovalOutcome(
            request_id=record.id,
            action=record.action,
            status=record.status,
            requested_by=record.requested_by,
            approved_by=approved_by,
            executed=executed,
            detail=detail,
        )

    def reject(
        self,
        *,
        organization_id: uuid.UUID,
        request_id: uuid.UUID,
        rejected_by: uuid.UUID,
        note: str,
    ) -> ApprovalOutcome:
        record = self._load_request(organization_id, request_id)
        if record.status != ApprovalStatus.PENDING.value:
            raise ConflictError(
                f"request is {record.status}, only PENDING can be rejected",
                code="approval_invalid_state",
                details={"status": record.status},
            )
        record.status = ApprovalStatus.REJECTED.value
        record.approved_by = rejected_by
        record.decided_at = utcnow()
        record.decision_note = note.strip()[:1000] if note else None
        self.session.flush()

        self._audit(
            organization_id=organization_id,
            action="ai.approval_rejected",
            record=record,
            actor_id=rejected_by,
            note=note,
        )
        return ApprovalOutcome(
            request_id=record.id,
            action=record.action,
            status=record.status,
            requested_by=record.requested_by,
            approved_by=rejected_by,
            executed=False,
            detail="rejected",
        )

    # -------------------------------------------------------------- queries
    def get(self, organization_id: uuid.UUID, request_id: uuid.UUID) -> ApprovalRequest:
        return self._load_request(organization_id, request_id)

    def list(
        self,
        organization_id: uuid.UUID,
        *,
        status: str | None = None,
        action: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ApprovalRequest], int]:
        from sqlalchemy import func

        conditions = [ApprovalRequest.organization_id == organization_id]
        if status:
            conditions.append(ApprovalRequest.status == status.upper())
        if action:
            conditions.append(ApprovalRequest.action == action.upper())
        total = int(
            self.session.execute(
                select(func.count(ApprovalRequest.id)).where(*conditions)
            ).scalar_one()
        )
        rows = list(
            self.session.execute(
                select(ApprovalRequest)
                .where(*conditions)
                .order_by(ApprovalRequest.requested_at.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        return rows, total

    # ------------------------------------------------------------- internals
    def _load_resource(
        self, organization_id: uuid.UUID, action: ApprovalAction, resource_id: uuid.UUID
    ) -> Any:
        if action is ApprovalAction.ACTIVATE_MODEL_VERSION:
            version = self.session.get(AIModelVersion, resource_id)
            if version is None or version.organization_id not in (None, organization_id):
                raise NotFoundError(f"model version {resource_id} not found")
            if version.is_serving:
                raise ConflictError(
                    "this version is already serving",
                    code="approval_resource_already_active",
                )
            return version
        if action is ApprovalAction.DISPOSE_RISK_ALERT:
            alert = self.session.get(AIRiskAlert, resource_id)
            if alert is None or alert.organization_id != organization_id:
                raise NotFoundError(f"alert {resource_id} not found")
            return alert
        raise ValidationError(f"unsupported action {action}", code="approval_action_unsupported")

    def _execute(
        self, organization_id: uuid.UUID, action: ApprovalAction, record: ApprovalRequest
    ) -> tuple[bool, str]:
        """Apply the approved action.

        Note what is *not* here: no ledger import, no balance write, no payment
        call. Both branches are confined to the AI layer.
        """
        if action is ApprovalAction.ACTIVATE_MODEL_VERSION:
            from ledgercore.modules.intelligence.mlops.registry import ModelRegistryService

            registry = ModelRegistryService(self.session, self.settings)
            version = registry.activate(record.resource_id)
            return True, f"model version {version.version} is now serving"

        if action is ApprovalAction.DISPOSE_RISK_ALERT:
            alert = self.session.get(AIRiskAlert, record.resource_id)
            if alert is None:
                raise NotFoundError("the alert disappeared before approval")
            # ``IN_REVIEW`` is a valid alert state; the disposition itself is
            # recorded in the approval record and the audit log, not by inventing
            # a status the schema does not define.
            alert.status = "IN_REVIEW"
            alert.reviewed_by = record.approved_by
            alert.reviewed_at = utcnow()
            alert.review_note = record.decision_note
            self.session.flush()
            return True, "alert flagged for disposition; no financial effect"

        return False, "no execution handler"

    def _load_request(
        self, organization_id: uuid.UUID, request_id: uuid.UUID
    ) -> ApprovalRequest:
        record = self.session.get(ApprovalRequest, request_id)
        if record is None or record.organization_id != organization_id:
            raise NotFoundError(f"approval request {request_id} not found")
        return record

    def _audit(
        self,
        *,
        organization_id: uuid.UUID,
        action: str,
        record: ApprovalRequest,
        actor_id: uuid.UUID,
        note: str,
    ) -> None:
        from ledgercore.modules.audit.service import AuditService

        AuditService(self.session, self.settings).record(
            action=action,
            resource_type="approval_request",
            resource_id=record.id,
            organization_id=organization_id,
            actor_id=actor_id,
            after_state={"status": record.status, "resource": record.resource_type},
            justification=note or None,
        )


__all__ = [
    "ACTION_RESOURCE",
    "DUAL_CONTROL_ACTIONS",
    "ApprovalAction",
    "ApprovalOutcome",
    "ApprovalService",
]
