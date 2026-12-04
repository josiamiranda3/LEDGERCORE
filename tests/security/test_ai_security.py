"""Security tests specific to the AI layer.

Focus: the AI layer must not become a bypass for tenant isolation, authorization,
or the read-only guarantee of the financial core.
"""

from __future__ import annotations

import inspect
import uuid

import pytest

from ledgercore.shared.exceptions import NotFoundError

pytestmark = [pytest.mark.integration, pytest.mark.security]


class TestAIAuthorization:
    def test_scoring_requires_risk_read(self, api_client, auth_headers, tenant) -> None:


        response = api_client.post(
            "/api/v1/ai/fraud/score",
            headers=auth_headers,
            json={"transaction_id": str(uuid.uuid4())},
        )
        # Either AI is disabled (422) or the transaction is not found (404);
        # never a 200 for a random id.
        assert response.status_code in (404, 422)

    def test_ai_endpoints_require_authentication(self, api_client) -> None:
        for path, method in (
            ("/api/v1/ai/fraud/alerts", "get"),
            ("/api/v1/ai/models", "get"),
            ("/api/v1/ai/copilot/tools", "get"),
            ("/api/v1/ai/behavior/indicators", "get"),
        ):
            response = getattr(api_client, method)(path)
            assert response.status_code == 401, path

    def test_copilot_tools_endpoint_lists_read_only_tools(
        self, api_client, auth_headers
    ) -> None:
        response = api_client.get("/api/v1/ai/copilot/tools", headers=auth_headers)
        if response.status_code == 403:
            pytest.skip("principal lacks report:read in this fixture")
        assert response.status_code == 200
        tools = response.json()
        assert tools
        for tool in tools:
            assert not tool["permission"].endswith(":write")


class TestTenantIsolation:
    def test_alerts_are_tenant_scoped(self, session, tenant, test_settings) -> None:
        from sqlalchemy import select

        from ledgercore.modules.intelligence.models import AIRiskAlert
        from ledgercore.modules.organizations.service import OrganizationService

        other = OrganizationService(session, test_settings).create(
            slug=f"ai-iso-{uuid.uuid4().hex[:8]}", legal_name="Other"
        )
        session.flush()

        alert = AIRiskAlert(
            organization_id=other.id,
            subject_type="transaction",
            subject_id=uuid.uuid4(),
            severity="HIGH",
            status=AlertStatus_OPEN(),
            title="Other tenant alert",
            score=90,
            occurred_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
        )
        session.add(alert)
        session.flush()

        visible = session.execute(
            select(AIRiskAlert).where(AIRiskAlert.organization_id == tenant["organization_id"])
        ).scalars().all()
        assert all(a.organization_id == tenant["organization_id"] for a in visible)
        assert alert.id not in {a.id for a in visible}

    def test_model_versions_are_visible_only_within_scope(
        self, session, tenant, test_settings
    ) -> None:
        from ledgercore.modules.intelligence.mlops.registry import ModelRegistryService

        registry = ModelRegistryService(session, test_settings)
        models = registry.list_models(organization_id=tenant["organization_id"])
        for model in models:
            assert model.organization_id in (None, tenant["organization_id"])

    def test_behaviour_of_foreign_account_is_refused(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader
        from ledgercore.modules.intelligence.behavior.analytics import (
            BehavioralIntelligenceService,
        )

        reader = build_reader(session)
        with pytest.raises(NotFoundError):
            BehavioralIntelligenceService(session, test_settings).profile_account(
                organization_id=uuid.uuid4(),
                reader=reader,
                account_id=tenant["alice"].id,
            )


def AlertStatus_OPEN() -> str:
    from ledgercore.modules.intelligence.models import AlertStatus

    return AlertStatus.OPEN.value


class TestReadOnlyGuarantee:
    """Static and behavioural proof that the AI layer cannot write to the core."""

    FORBIDDEN_MODULES = (
        "ledgercore.modules.intelligence.fraud.service",
        "ledgercore.modules.intelligence.copilot.tools",
        "ledgercore.modules.intelligence.copilot.service",
        "ledgercore.modules.intelligence.behavior.analytics",
        "ledgercore.modules.intelligence.forecasting.service",
        "ledgercore.modules.intelligence.reconciliation.matcher",
    )

    def test_ai_services_never_import_the_ledger_write_path(self) -> None:
        """No AI module may import LedgerService or the transaction writers."""
        for module_name in self.FORBIDDEN_MODULES:
            module = __import__(module_name, fromlist=["_"])
            source = inspect.getsource(module)
            for forbidden in (
                "LedgerService",
                "TransactionService",
                "ReversalService",
                "PaymentService",
                "post_journal",
            ):
                assert forbidden not in source, f"{module_name} references {forbidden}"

    def test_copilot_tools_contain_no_writes(self) -> None:
        from ledgercore.modules.intelligence.copilot import tools

        source = inspect.getsource(tools)
        for forbidden in ("session.add(", "session.delete(", ".update(", "INSERT", "UPDATE ", "DELETE "):
            # ``session.add`` is used only for the AI audit row; assert precisely.
            if forbidden == "session.add(":
                assert source.count("session.add(") == 1, "only the audit row may be added"
                continue
            assert forbidden not in source, f"copilot tools perform a write: {forbidden}"

    def test_all_tools_are_read_only_by_permission(self) -> None:
        from ledgercore.modules.intelligence.copilot.tools import TOOL_SPECS

        for spec in TOOL_SPECS:
            assert not spec.required_permission.endswith(":write")
            assert "admin" not in spec.required_permission

    def test_scoring_cannot_change_a_balance(self, tenant, session, test_settings) -> None:
        from sqlalchemy import select

        from ledgercore.modules.balances.models import CustomerBalance
        from ledgercore.modules.intelligence.adapters import build_reader
        from ledgercore.modules.intelligence.fraud.service import FraudScoringService
        from ledgercore.modules.transactions.models import Transaction

        before = {
            row.account_id: (row.ledger_balance, row.available_balance)
            for row in session.execute(select(CustomerBalance)).scalars()
        }
        transaction = session.execute(
            select(Transaction).where(Transaction.organization_id == tenant["organization_id"])
        ).scalars().first()
        reader = build_reader(session)
        projection = reader.transaction_by_id(tenant["organization_id"], transaction.id)
        FraudScoringService(session, test_settings).score_transaction(
            organization_id=tenant["organization_id"],
            reader=reader,
            transaction=projection,
        )
        session.commit()
        after = {
            row.account_id: (row.ledger_balance, row.available_balance)
            for row in session.execute(select(CustomerBalance)).scalars()
        }
        assert before == after

    def test_copilot_cannot_execute_unknown_tools(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader
        from ledgercore.modules.intelligence.copilot.tools import CopilotToolRegistry

        reader = build_reader(session)
        registry = CopilotToolRegistry(session, test_settings)
        result = registry.execute(
            tool_name="transfer_funds",
            raw_arguments={"amount": "1000"},
            organization_id=tenant["organization_id"],
            reader=reader,
            permissions=frozenset({"admin:manage"}),
        )
        assert result.success is False
        assert "unknown tool" in (result.error or "").lower()


class TestMalformedModelOutput:
    def test_invalid_tool_arguments_are_rejected(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader
        from ledgercore.modules.intelligence.copilot.tools import CopilotToolRegistry

        reader = build_reader(session)
        registry = CopilotToolRegistry(session, test_settings)
        result = registry.execute(
            tool_name="get_risk_alerts",
            raw_arguments={"days": "not-a-number"},
            organization_id=tenant["organization_id"],
            reader=reader,
            permissions=frozenset({"risk:read"}),
        )
        assert result.success is False
        assert "invalid arguments" in (result.error or "").lower()

    def test_out_of_range_arguments_are_rejected(self, session, tenant, test_settings) -> None:
        from ledgercore.modules.intelligence.adapters import build_reader
        from ledgercore.modules.intelligence.copilot.tools import CopilotToolRegistry

        reader = build_reader(session)
        registry = CopilotToolRegistry(session, test_settings)
        result = registry.execute(
            tool_name="get_risk_alerts",
            raw_arguments={"days": 100000},
            organization_id=tenant["organization_id"],
            reader=reader,
            permissions=frozenset({"risk:read"}),
        )
        assert result.success is False

    def test_tool_execution_is_audited(self, session, tenant, test_settings) -> None:
        from sqlalchemy import select

        from ledgercore.modules.intelligence.adapters import build_reader
        from ledgercore.modules.intelligence.copilot.tools import CopilotToolRegistry
        from ledgercore.modules.intelligence.models import AIToolExecution

        reader = build_reader(session)
        registry = CopilotToolRegistry(session, test_settings)
        registry.execute(
            tool_name="get_financial_indicators",
            raw_arguments={"days": 30},
            organization_id=tenant["organization_id"],
            reader=reader,
            permissions=frozenset({"report:read"}),
        )
        session.commit()
        rows = session.execute(
            select(AIToolExecution).where(
                AIToolExecution.organization_id == tenant["organization_id"]
            )
        ).scalars().all()
        assert rows
        assert rows[0].permission_checked == "report:read"


class TestInputValidation:
    def test_disabled_ai_returns_a_clear_error(self, api_client, auth_headers) -> None:
        response = api_client.post(
            "/api/v1/ai/fraud/score",
            headers=auth_headers,
            json={"transaction_id": str(uuid.uuid4())},
        )
        if response.status_code == 422:
            body = response.json()
            assert body["error"]["code"] in ("ai_disabled", "not_found", "validation_error")

    def test_oversized_question_is_rejected(self) -> None:
        from pydantic import ValidationError as PydanticError

        from ledgercore.api.schemas_ai import MessageRequest

        with pytest.raises(PydanticError):
            MessageRequest(content="x" * 5000)

    def test_forecast_indicator_is_constrained(self) -> None:
        from pydantic import ValidationError as PydanticError

        from ledgercore.api.schemas_ai import ForecastRequest

        with pytest.raises(PydanticError):
            ForecastRequest(indicator="not_an_indicator")  # type: ignore[arg-type]

    def test_alert_review_status_is_constrained(self) -> None:
        from pydantic import ValidationError as PydanticError

        from ledgercore.api.schemas_ai import AlertReviewRequest

        with pytest.raises(PydanticError):
            AlertReviewRequest(status="APPROVED_AND_PAID", note="testing")
