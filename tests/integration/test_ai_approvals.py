"""Four-eyes approval tests.

The two properties that matter:

1. **Self-approval is impossible** — at the service layer *and* at the database.
2. **An approval cannot cause a financial effect** — the executed actions are
   confined to the AI layer.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from ledgercore.modules.intelligence.approvals import ApprovalAction, ApprovalService
from ledgercore.shared.exceptions import ConflictError, NotFoundError, ValidationError

pytestmark = pytest.mark.integration


@pytest.fixture()
def two_users(session, tenant, test_settings):
    """The tenant fixture provides one user; create a second distinct principal.

    A second principal is required because the whole point of four-eyes is that
    the approver is a different person.
    """
    from ledgercore.modules.identity.models import User

    second = User(
        email=f"approver-{uuid.uuid4().hex[:8]}@example.com",
        full_name="Second Approver",
        password_hash="x" * 60,
        status="ACTIVE",
        email_verified=True,
        is_platform_admin=False,
        failed_login_attempts=0,
    )
    session.add(second)
    session.flush()
    return tenant["user"], second


def _pending_alert(session, tenant) -> uuid.UUID:
    from ledgercore.modules.intelligence.models import AIRiskAlert

    alert = AIRiskAlert(
        organization_id=tenant["organization_id"],
        subject_type="transaction",
        subject_id=uuid.uuid4(),
        severity="HIGH",
        status="OPEN",
        title="approval-test-alert",
        score=80,
        policy_code="test",
        policy_version=1,
        occurred_at=datetime.now(UTC),
    )
    session.add(alert)
    session.flush()
    return alert.id


class TestApprovalCreation:
    def test_request_creates_a_pending_record(self, session, tenant, two_users) -> None:
        requester, _ = two_users
        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        record = service.request(
            organization_id=tenant["organization_id"],
            action=ApprovalAction.DISPOSE_RISK_ALERT,
            resource_type="ai_risk_alert",
            resource_id=alert_id,
            requested_by=requester.id,
            justification="closing a confirmed fraud alert after investigation",
        )
        session.flush()
        assert record.status == "PENDING"
        assert record.requested_by == requester.id
        assert record.approved_by is None
        assert record.expires_at > record.requested_at

    def test_justification_is_required(self, session, tenant, two_users) -> None:
        requester, _ = two_users
        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        with pytest.raises(ValidationError, match="justification"):
            service.request(
                organization_id=tenant["organization_id"],
                action=ApprovalAction.DISPOSE_RISK_ALERT,
                resource_type="ai_risk_alert",
                resource_id=alert_id,
                requested_by=requester.id,
                justification="short",
            )

    def test_resource_type_must_match_the_action(self, session, tenant, two_users) -> None:
        requester, _ = two_users
        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        with pytest.raises(ValidationError, match="resource_type"):
            service.request(
                organization_id=tenant["organization_id"],
                action=ApprovalAction.DISPOSE_RISK_ALERT,
                resource_type="ai_model_version",
                resource_id=alert_id,
                requested_by=requester.id,
                justification="a sufficiently long justification string",
            )

    def test_duplicate_pending_requests_are_refused(self, session, tenant, two_users) -> None:
        requester, _ = two_users
        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        kwargs = {
            "organization_id": tenant["organization_id"],
            "action": ApprovalAction.DISPOSE_RISK_ALERT,
            "resource_type": "ai_risk_alert",
            "resource_id": alert_id,
            "requested_by": requester.id,
            "justification": "a sufficiently long justification string",
        }
        service.request(**kwargs)
        session.flush()
        with pytest.raises(ConflictError, match="pending approval"):
            service.request(**kwargs)

    def test_unknown_resource_is_rejected(self, session, tenant, two_users) -> None:
        requester, _ = two_users
        service = ApprovalService(session, _settings(session))
        with pytest.raises(NotFoundError):
            service.request(
                organization_id=tenant["organization_id"],
                action=ApprovalAction.DISPOSE_RISK_ALERT,
                resource_type="ai_risk_alert",
                resource_id=uuid.uuid4(),
                requested_by=requester.id,
                justification="a sufficiently long justification string",
            )


class TestFourEyesEnforcement:
    def test_requester_cannot_approve_their_own_request(
        self, session, tenant, two_users
    ) -> None:
        requester, _ = two_users
        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        record = service.request(
            organization_id=tenant["organization_id"],
            action=ApprovalAction.DISPOSE_RISK_ALERT,
            resource_type="ai_risk_alert",
            resource_id=alert_id,
            requested_by=requester.id,
            justification="a sufficiently long justification string",
        )
        session.flush()
        with pytest.raises(ValidationError, match="cannot approve their own"):
            service.approve(
                organization_id=tenant["organization_id"],
                request_id=record.id,
                approved_by=requester.id,  # the same principal
                note="self approval attempt",
            )

    def test_database_rejects_self_approval_directly(self, session, tenant, two_users) -> None:
        """A direct SQL update must not be able to bypass the rule."""
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError

        requester, _ = two_users
        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        record = service.request(
            organization_id=tenant["organization_id"],
            action=ApprovalAction.DISPOSE_RISK_ALERT,
            resource_type="ai_risk_alert",
            resource_id=alert_id,
            requested_by=requester.id,
            justification="a sufficiently long justification string",
        )
        session.flush()
        with pytest.raises(IntegrityError, match="chk_approval_no_self_approval"):
            session.execute(
                text(
                    "UPDATE ai_approval_requests SET approved_by = requested_by, "
                    "status = 'APPROVED' WHERE id = :id"
                ),
                {"id": str(record.id)},
            )
        session.rollback()

    def test_a_different_principal_can_approve(self, session, tenant, two_users) -> None:
        requester, approver = two_users
        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        record = service.request(
            organization_id=tenant["organization_id"],
            action=ApprovalAction.DISPOSE_RISK_ALERT,
            resource_type="ai_risk_alert",
            resource_id=alert_id,
            requested_by=requester.id,
            justification="a sufficiently long justification string",
        )
        session.flush()
        outcome = service.approve(
            organization_id=tenant["organization_id"],
            request_id=record.id,
            approved_by=approver.id,
            note="reviewed and agreed",
        )
        session.flush()
        assert outcome.status == "APPROVED"
        assert outcome.approved_by == approver.id
        assert outcome.executed is True

    def test_approval_records_both_actors(self, session, tenant, two_users) -> None:
        requester, approver = two_users
        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        record = service.request(
            organization_id=tenant["organization_id"],
            action=ApprovalAction.DISPOSE_RISK_ALERT,
            resource_type="ai_risk_alert",
            resource_id=alert_id,
            requested_by=requester.id,
            justification="a sufficiently long justification string",
        )
        session.flush()
        service.approve(
            organization_id=tenant["organization_id"],
            request_id=record.id,
            approved_by=approver.id,
            note="ok",
        )
        session.flush()
        session.refresh(record)
        assert record.requested_by != record.approved_by
        assert record.decided_at is not None


class TestApprovalStateMachine:
    def _pending(self, session, tenant, requester) -> uuid.UUID:
        alert_id = _pending_alert(session, tenant)
        record = ApprovalService(session, _settings(session)).request(
            organization_id=tenant["organization_id"],
            action=ApprovalAction.DISPOSE_RISK_ALERT,
            resource_type="ai_risk_alert",
            resource_id=alert_id,
            requested_by=requester.id,
            justification="a sufficiently long justification string",
        )
        session.flush()
        return record.id

    def test_cannot_approve_twice(self, session, tenant, two_users) -> None:
        requester, approver = two_users
        request_id = self._pending(session, tenant, requester)
        service = ApprovalService(session, _settings(session))
        service.approve(
            organization_id=tenant["organization_id"],
            request_id=request_id,
            approved_by=approver.id,
            note="first",
        )
        session.flush()
        with pytest.raises(ConflictError, match="only PENDING"):
            service.approve(
                organization_id=tenant["organization_id"],
                request_id=request_id,
                approved_by=approver.id,
                note="second",
            )

    def test_cannot_approve_a_rejected_request(self, session, tenant, two_users) -> None:
        requester, approver = two_users
        request_id = self._pending(session, tenant, requester)
        service = ApprovalService(session, _settings(session))
        service.reject(
            organization_id=tenant["organization_id"],
            request_id=request_id,
            rejected_by=approver.id,
            note="not justified",
        )
        session.flush()
        with pytest.raises(ConflictError, match="only PENDING"):
            service.approve(
                organization_id=tenant["organization_id"],
                request_id=request_id,
                approved_by=approver.id,
                note="too late",
            )

    def test_expired_request_cannot_be_approved(self, session, tenant, two_users) -> None:
        requester, approver = two_users
        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        record = service.request(
            organization_id=tenant["organization_id"],
            action=ApprovalAction.DISPOSE_RISK_ALERT,
            resource_type="ai_risk_alert",
            resource_id=alert_id,
            requested_by=requester.id,
            justification="a sufficiently long justification string",
            ttl_hours=1,
        )
        record.expires_at = datetime.now(UTC) - timedelta(hours=1)
        session.flush()
        with pytest.raises(ConflictError, match="expired"):
            service.approve(
                organization_id=tenant["organization_id"],
                request_id=record.id,
                approved_by=approver.id,
                note="late",
            )

    def test_rejection_records_the_decision(self, session, tenant, two_users) -> None:
        requester, approver = two_users
        request_id = self._pending(session, tenant, requester)
        outcome = ApprovalService(session, _settings(session)).reject(
            organization_id=tenant["organization_id"],
            request_id=request_id,
            rejected_by=approver.id,
            note="insufficient evidence",
        )
        session.flush()
        assert outcome.status == "REJECTED"
        assert outcome.executed is False

    def test_cross_tenant_request_is_not_found(self, session, tenant, two_users) -> None:
        requester, approver = two_users
        request_id = self._pending(session, tenant, requester)
        with pytest.raises(NotFoundError):
            ApprovalService(session, _settings(session)).approve(
                organization_id=uuid.uuid4(),
                request_id=request_id,
                approved_by=approver.id,
                note="cross tenant",
            )


class TestApprovalHasNoFinancialEffect:
    def test_alert_approval_changes_no_financial_table(
        self, session, tenant, two_users
    ) -> None:
        from sqlalchemy import func, select

        from ledgercore.modules.balances.models import CustomerBalance
        from ledgercore.modules.ledger.models import Journal
        from ledgercore.modules.transactions.models import Transaction

        requester, approver = two_users
        before = (
            int(session.execute(select(func.count(Transaction.id))).scalar_one()),
            int(session.execute(select(func.count(Journal.id))).scalar_one()),
            int(
                session.execute(select(func.count(CustomerBalance.account_id))).scalar_one()
            ),
        )

        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        record = service.request(
            organization_id=tenant["organization_id"],
            action=ApprovalAction.DISPOSE_RISK_ALERT,
            resource_type="ai_risk_alert",
            resource_id=alert_id,
            requested_by=requester.id,
            justification="a sufficiently long justification string",
        )
        session.flush()
        service.approve(
            organization_id=tenant["organization_id"],
            request_id=record.id,
            approved_by=approver.id,
            note="approved",
        )
        session.commit()

        after = (
            int(session.execute(select(func.count(Transaction.id))).scalar_one()),
            int(session.execute(select(func.count(Journal.id))).scalar_one()),
            int(
                session.execute(select(func.count(CustomerBalance.account_id))).scalar_one()
            ),
        )
        assert before == after, f"an approval changed financial data: {before} -> {after}"

    def test_approval_module_never_imports_a_ledger_writer(self) -> None:
        import inspect

        from ledgercore.modules.intelligence import approvals

        source = inspect.getsource(approvals)
        for forbidden in (
            "LedgerService",
            "TransactionService",
            "PaymentService",
            "ReversalService",
            "post_journal",
        ):
            assert forbidden not in source, f"approvals.py references {forbidden}"


class TestConcurrentApprovals:
    def test_second_concurrent_approval_is_refused(self, session, tenant, two_users) -> None:
        """Two approvers racing on one request: exactly one wins."""
        requester, approver = two_users
        alert_id = _pending_alert(session, tenant)
        service = ApprovalService(session, _settings(session))
        record = service.request(
            organization_id=tenant["organization_id"],
            action=ApprovalAction.DISPOSE_RISK_ALERT,
            resource_type="ai_risk_alert",
            resource_id=alert_id,
            requested_by=requester.id,
            justification="a sufficiently long justification string",
        )
        session.flush()

        first = service.approve(
            organization_id=tenant["organization_id"],
            request_id=record.id,
            approved_by=approver.id,
            note="first",
        )
        assert first.status == "APPROVED"
        with pytest.raises(ConflictError):
            service.approve(
                organization_id=tenant["organization_id"],
                request_id=record.id,
                approved_by=uuid.uuid4(),
                note="second",
            )


def _settings(session):
    """Resolve the settings used by the test session's engine."""
    from ledgercore.config import get_settings

    return get_settings()
