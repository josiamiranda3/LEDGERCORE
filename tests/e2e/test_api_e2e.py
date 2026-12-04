"""End-to-end API tests exercising the HTTP layer against PostgreSQL."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.e2e]


class TestAuthenticationAPI:
    def test_register_returns_tokens(self, api_client) -> None:
        response = api_client.post(
            "/api/v1/auth/register",
            json={
                "email": f"api-{uuid.uuid4().hex[:8]}@example.com",
                "password": "Str0ngPassw0rd!",
                "full_name": "API User",
            },
        )
        assert response.status_code == 201
        body = response.json()
        assert body["access_token"]
        assert body["refresh_token"]
        assert body["token_type"] == "Bearer"

    def test_duplicate_email_conflicts(self, api_client, tenant) -> None:
        response = api_client.post(
            "/api/v1/auth/register",
            json={
                "email": tenant["user"].email,
                "password": "Str0ngPassw0rd!",
                "full_name": "Duplicate",
            },
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "email_taken"

    def test_me_requires_authentication(self, api_client) -> None:
        assert api_client.get("/api/v1/auth/me").status_code == 401

    def test_me_returns_permissions(self, api_client, auth_headers) -> None:
        response = api_client.get("/api/v1/auth/me", headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["role"] == "OWNER"
        assert "account:write" in body["permissions"]

    def test_malformed_bearer_rejected(self, api_client) -> None:
        response = api_client.get(
            "/api/v1/auth/me", headers={"Authorization": "NotBearer token"}
        )
        assert response.status_code == 401


class TestAccountsAPI:
    def test_create_and_fetch_account(self, api_client, auth_headers) -> None:
        create = api_client.post(
            "/api/v1/accounts",
            headers=auth_headers,
            json={"display_name": "New Account", "account_type": "CHECKING", "currency": "BRL"},
        )
        assert create.status_code == 201
        account_id = create.json()["id"]

        fetched = api_client.get(f"/api/v1/accounts/{account_id}", headers=auth_headers)
        assert fetched.status_code == 200
        assert fetched.json()["display_name"] == "New Account"

    def test_balance_endpoint(self, api_client, auth_headers, tenant) -> None:
        response = api_client.get(
            f"/api/v1/accounts/{tenant['alice'].id}/balance", headers=auth_headers
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ledger_balance"] == "10000.00" or Decimal(body["ledger_balance"]) == Decimal(
            "10000"
        )
        assert isinstance(body["ledger_balance"], str), "money must never be a JSON float"

    def test_unknown_account_404(self, api_client, auth_headers) -> None:
        response = api_client.get(f"/api/v1/accounts/{uuid.uuid4()}", headers=auth_headers)
        assert response.status_code == 404

    def test_pagination_metadata(self, api_client, auth_headers) -> None:
        response = api_client.get(
            "/api/v1/accounts", headers=auth_headers, params={"page_size": 1}
        )
        assert response.status_code == 200
        meta = response.json()["meta"]
        assert meta["page_size"] == 1
        assert meta["total"] >= 2
        assert len(response.json()["items"]) == 1

    def test_invalid_page_size_rejected(self, api_client, auth_headers) -> None:
        response = api_client.get(
            "/api/v1/accounts", headers=auth_headers, params={"page_size": 1000}
        )
        assert response.status_code == 422


class TestTransferAPI:
    def test_transfer_success(self, api_client, auth_headers, tenant) -> None:
        response = api_client.post(
            "/api/v1/transfers",
            headers=auth_headers,
            json={
                "source_account_id": str(tenant["alice"].id),
                "destination_account_id": str(tenant["bob"].id),
                "amount": "100.00",
                "currency": "BRL",
            },
        )
        assert response.status_code == 201
        assert response.json()["status"] == "COMPLETED"

    def test_idempotent_transfer(self, api_client, auth_headers, tenant) -> None:
        key = f"idem-{uuid.uuid4()}"
        body = {
            "source_account_id": str(tenant["alice"].id),
            "destination_account_id": str(tenant["bob"].id),
            "amount": "50.00",
            "currency": "BRL",
        }
        first = api_client.post(
            "/api/v1/transfers", headers={**auth_headers, "Idempotency-Key": key}, json=body
        )
        second = api_client.post(
            "/api/v1/transfers", headers={**auth_headers, "Idempotency-Key": key}, json=body
        )
        assert first.status_code == 201
        assert second.status_code == 201
        assert first.json()["id"] == second.json()["id"]

    def test_transfer_requires_permission(self, api_client, auth_headers, tenant) -> None:
        # A VIEWER may read but never move money.
        viewer = api_client.post(
            "/api/v1/auth/register",
            json={
                "email": f"viewer-{uuid.uuid4().hex[:8]}@example.com",
                "password": "Str0ngPassw0rd!",
                "full_name": "Viewer",
            },
        )
        viewer_token = viewer.json()["access_token"]
        response = api_client.post(
            "/api/v1/transfers",
            headers={"Authorization": f"Bearer {viewer_token}"},
            json={
                "source_account_id": str(tenant["alice"].id),
                "destination_account_id": str(tenant["bob"].id),
                "amount": "1.00",
                "currency": "BRL",
            },
        )
        assert response.status_code in (401, 403)

    def test_error_envelope_shape(self, api_client, auth_headers) -> None:
        response = api_client.post(
            "/api/v1/transfers",
            headers=auth_headers,
            json={
                "source_account_id": str(uuid.uuid4()),
                "destination_account_id": str(uuid.uuid4()),
                "amount": "1.00",
                "currency": "BRL",
            },
        )
        assert response.status_code == 404
        body = response.json()
        assert "error" in body and "code" in body["error"] and "message" in body["error"]
        assert "request_id" in body


class TestLedgerAPI:
    def test_ledger_accounts_listed(self, api_client, auth_headers) -> None:
        response = api_client.get("/api/v1/ledger/accounts", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["meta"]["total"] >= 15

    def test_journal_detail_includes_entries(self, api_client, auth_headers, tenant) -> None:
        journals = api_client.get("/api/v1/ledger/journals", headers=auth_headers)
        assert journals.status_code == 200
        journal_id = journals.json()["items"][0]["id"]
        detail = api_client.get(f"/api/v1/ledger/journals/{journal_id}", headers=auth_headers)
        assert detail.status_code == 200
        assert len(detail.json()["entries"]) >= 2

    def test_integrity_endpoint_reports_balanced(self, api_client, auth_headers) -> None:
        response = api_client.get("/api/v1/ledger/integrity", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["ok"] is True


class TestObservabilityAPI:
    def test_health(self, api_client) -> None:
        assert api_client.get("/health").status_code == 200

    def test_metrics_are_prometheus_formatted(self, api_client) -> None:
        response = api_client.get("/metrics")
        assert response.status_code == 200
        assert b"ledgercore_http_requests_total" in response.content
        assert b"ledgercore_outbox_backlog" in response.content

    def test_metrics_do_not_leak_account_ids(self, api_client, auth_headers, tenant) -> None:
        api_client.get(f"/api/v1/accounts/{tenant['alice'].id}/balance", headers=auth_headers)
        content = api_client.get("/metrics").content.decode()
        assert str(tenant["alice"].id) not in content

    def test_request_id_is_echoed(self, api_client) -> None:
        response = api_client.get("/health", headers={"x-request-id": "trace-me-123"})
        assert response.headers.get("x-request-id") == "trace-me-123"

    def test_openapi_is_available(self, api_client) -> None:
        response = api_client.get("/openapi.json")
        assert response.status_code == 200
        spec = response.json()
        assert spec["info"]["title"].startswith("LEDGERCORE")
        assert len(spec["paths"]) >= 50


class TestTenantIsolationAPI:
    def test_cannot_read_other_tenant_account(self, api_client, tenant) -> None:
        other = api_client.post(
            "/api/v1/auth/register",
            json={
                "email": f"other-{uuid.uuid4().hex[:8]}@example.com",
                "password": "Str0ngPassw0rd!",
                "full_name": "Other",
            },
        )
        other_token = other.json()["access_token"]
        # No organization context at all: tenant-scoped endpoints must refuse.
        response = api_client.get(
            f"/api/v1/accounts/{tenant['alice'].id}",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert response.status_code in (403, 404)


class TestReportsAPI:
    def test_transaction_report(self, api_client, auth_headers) -> None:
        response = api_client.get("/api/v1/reports/transactions", headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["total_transactions"] >= 0
        assert isinstance(body["total_volume"], str)

    def test_balances_report(self, api_client, auth_headers) -> None:
        response = api_client.get("/api/v1/reports/balances", headers=auth_headers)
        assert response.status_code == 200
        assert Decimal(response.json()["total_ledger_balance"]) >= 0
