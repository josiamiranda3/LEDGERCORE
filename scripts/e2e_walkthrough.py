"""End-to-end HTTP walkthrough against a live PostgreSQL database.

Exercises the public API exactly as a client would: register, create an
organization, create accounts, deposit, transfer with idempotency, reserve,
pay, refund, convert FX, reconcile, and audit.

Run with::

    python scripts/e2e_walkthrough.py
"""

from __future__ import annotations

import os
import sys
import uuid
from decimal import Decimal

os.environ.setdefault(
    "LEDGERCORE_DATABASE_URL",
    "postgresql+psycopg://ledgercore:ledgercore_dev@127.0.0.1:55432/ledgercore",
)
os.environ.setdefault("LEDGERCORE_LOG_JSON", "false")
os.environ.setdefault("LEDGERCORE_RATE_LIMIT_ENABLED", "false")

from fastapi.testclient import TestClient

from ledgercore.config import get_settings
from ledgercore.main import create_app
from ledgercore.models_registry import Base
from ledgercore.shared.database import build_engine, configure_database

CHECKS: list[tuple[str, bool, str]] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((label, condition, detail))
    marker = "PASS" if condition else "FAIL"
    print(f"  [{marker}] {label}" + (f" â€” {detail}" if detail else ""))


def main() -> int:
    settings = get_settings()
    engine = build_engine(settings)
    configure_database(engine)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    from ledgercore.bootstrap import bootstrap_reference_data
    from ledgercore.shared.database import get_session_factory

    with get_session_factory()() as session:
        bootstrap_reference_data(session, settings)
        session.commit()

    app = create_app(settings)
    client = TestClient(app, raise_server_exceptions=False)

    print("\n== health ==")
    r = client.get("/health")
    check("GET /health", r.status_code == 200, str(r.json()))
    r = client.get("/api/v1/admin/health")
    check("GET /api/v1/health", r.status_code == 200, str(r.json().get("status")))
    r = client.get("/metrics")
    check("GET /metrics", r.status_code == 200 and b"ledgercore_http_requests_total" in r.content)

    print("\n== auth ==")
    email = f"e2e-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "Str0ngPassw0rd!", "full_name": "E2E Tester"},
    )
    check("POST /auth/register", r.status_code == 201, f"status={r.status_code}")
    tokens = r.json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    r = client.get("/api/v1/auth/me", headers=headers)
    check("GET /auth/me", r.status_code == 200, str(r.json().get("role")))

    r = client.post(
        "/api/v1/auth/login", json={"email": email, "password": "wrong-password"}
    )
    check("login with wrong password -> 401", r.status_code == 401, r.json()["error"]["code"])

    r = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    check("POST /auth/refresh rotates", r.status_code == 200)
    r.json()

    print("\n== organization ==")
    slug = f"e2e-{uuid.uuid4().hex[:8]}"
    r = client.post(
        "/api/v1/organizations",
        headers=headers,
        json={
            "slug": slug,
            "legal_name": "E2E Testing Ltda.",
            "organization_type": "FINTECH",
            "country_code": "BR",
            "functional_currency": "BRL",
        },
    )
    check("POST /organizations", r.status_code == 201, f"status={r.status_code} {r.text[:120]}")
    organization_id = r.json()["id"]

    r = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Str0ngPassw0rd!", "organization_id": organization_id},
    )
    check("login bound to organization", r.status_code == 200)
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    print("\n== accounts ==")
    numbers = {}
    for label, account_type in (("alice", "CHECKING"), ("bob", "WALLET"), ("merchant", "MERCHANT")):
        r = client.post(
            "/api/v1/accounts",
            headers=headers,
            json={
                "display_name": f"E2E {label.title()}",
                "account_type": account_type,
                "currency": "BRL",
                "per_transaction_limit": "50000.00",
                "daily_limit": "200000.00",
            },
        )
        check(f"POST /accounts ({label})", r.status_code == 201, f"status={r.status_code} {r.text[:100]}")
        numbers[label] = r.json()

    alice, bob, _merchant = numbers["alice"], numbers["bob"], numbers["merchant"]

    r = client.get("/api/v1/accounts", headers=headers, params={"page_size": 10})
    check("GET /accounts", r.status_code == 200 and r.json()["meta"]["total"] == 3)
    r = client.get("/api/v1/accounts", headers=headers, params={"status": "ACTIVE"})
    check("filter accounts by status", r.status_code == 200 and r.json()["meta"]["total"] == 3)

    print("\n== deposits ==")
    r = client.post(
        "/api/v1/deposits",
        headers=headers,
        json={"account_id": alice["id"], "amount": "10000.00", "currency": "BRL"},
    )
    check("POST /deposits", r.status_code == 201, f"status={r.status_code} {r.text[:120]}")
    r = client.post(
        "/api/v1/deposits",
        headers=headers,
        json={"account_id": bob["id"], "amount": "2500.00", "currency": "BRL"},
    )
    check("POST /deposits (bob)", r.status_code == 201)

    r = client.get(f"/api/v1/accounts/{alice['id']}/balance", headers=headers)
    check("alice balance 10000.00", r.json()["ledger_balance"] == "10000.000000000000", str(r.json()))

    print("\n== transfers & idempotency ==")
    idem = f"e2e-{uuid.uuid4()}"
    body = {
        "source_account_id": alice["id"],
        "destination_account_id": bob["id"],
        "amount": "1234.56",
        "currency": "BRL",
        "description": "E2E transfer",
    }
    r1 = client.post("/api/v1/transfers", headers={**headers, "Idempotency-Key": idem}, json=body)
    check("POST /transfers", r1.status_code == 201, f"{r1.status_code} {r1.text[:120]}")
    r2 = client.post("/api/v1/transfers", headers={**headers, "Idempotency-Key": idem}, json=body)
    check(
        "idempotent replay returns same transaction",
        r2.status_code == 201 and r2.json()["id"] == r1.json()["id"],
    )

    changed = dict(body)
    changed["amount"] = "9.99"
    r3 = client.post("/api/v1/transfers", headers={**headers, "Idempotency-Key": idem}, json=changed)
    check("same key + different payload -> 409", r3.status_code == 409, r3.json()["error"]["code"])

    r = client.get(f"/api/v1/accounts/{alice['id']}/balance", headers=headers)
    check("alice debited once", r.json()["ledger_balance"] == "8765.440000000000", r.json()["ledger_balance"])

    print("\n== insufficient funds ==")
    r = client.post(
        "/api/v1/transfers",
        headers=headers,
        json={
            "source_account_id": bob["id"],
            "destination_account_id": alice["id"],
            "amount": "999999.99",
            "currency": "BRL",
        },
    )
    check("overdraft rejected", r.status_code in (422, 409), f"{r.status_code} {r.json()['error']['code']}")

    print("\n== currency mismatch ==")
    r = client.post(
        "/api/v1/accounts",
        headers=headers,
        json={"display_name": "E2E USD", "account_type": "CHECKING", "currency": "USD"},
    )
    usd = r.json()
    r = client.post(
        "/api/v1/transfers",
        headers=headers,
        json={
            "source_account_id": alice["id"],
            "destination_account_id": usd["id"],
            "amount": "10.00",
            "currency": "BRL",
        },
    )
    check("cross-currency transfer rejected", r.status_code == 422, r.json()["error"]["code"])

    print("\n== ledger ==")
    r = client.get("/api/v1/ledger/integrity", headers=headers)
    check("ledger integrity", r.status_code == 200 and r.json()["ok"] is True, str(r.json()))
    r = client.get("/api/v1/ledger/journals", headers=headers)
    check("GET /ledger/journals", r.status_code == 200 and r.json()["meta"]["total"] >= 3)

    print("\n== statement ==")
    r = client.get(f"/api/v1/accounts/{alice['id']}/statement", headers=headers)
    check(
        "statement reconciles to balance",
        r.status_code == 200
        and r.json()["closing_balance"] == "8765.440000000000",
        r.json().get("closing_balance"),
    )

    print("\n== reservations ==")
    r = client.post(
        "/api/v1/reservations",
        headers=headers,
        json={"account_id": bob["id"], "amount": "500.00", "currency": "BRL", "ttl_seconds": 600},
    )
    check("POST /reservations", r.status_code == 201, f"{r.status_code}")
    reservation_id = r.json()["id"]
    r = client.get(f"/api/v1/accounts/{bob['id']}/balance", headers=headers)
    check(
        "reserved reduces available",
        r.json()["reserved_amount"] == "500.000000000000"
        and r.json()["available_balance"] == "3234.560000000000",
        str(r.json()),
    )
    r = client.post(
        f"/api/v1/reservations/{reservation_id}/release",
        headers=headers,
        json={"reason": "E2E release"},
    )
    check("release reservation", r.status_code == 200)
    r = client.post(
        f"/api/v1/reservations/{reservation_id}/release",
        headers=headers,
        json={"reason": "double release"},
    )
    check("double release rejected", r.status_code == 409, r.json()["error"]["code"])

    print("\n== payments ==")
    r = client.get("/api/v1/payments/providers/available", headers=headers)
    check("providers available", r.status_code == 200 and len(r.json()) == 2, str(len(r.json())))

    r = client.post(
        "/api/v1/payments",
        headers=headers,
        json={
            "source_account_id": alice["id"],
            "amount": "300.00",
            "currency": "BRL",
            "provider_code": "simulated_fast",
            "description": "E2E payment",
        },
    )
    check("POST /payments (fast)", r.status_code == 201, f"{r.status_code} {r.text[:150]}")
    payment_id = r.json()["id"]
    check("payment AUTHORIZED", r.json()["status"] == "AUTHORIZED", r.json()["status"])

    r = client.post(f"/api/v1/payments/{payment_id}/capture", headers=headers, json={})
    check("capture payment", r.status_code == 200 and r.json()["status"] == "CAPTURED", r.json().get("status"))
    r = client.post(
        f"/api/v1/payments/{payment_id}/settle", headers=headers, json={"provider_fee": "5.00"}
    )
    check("settle payment", r.status_code == 200 and r.json()["status"] == "SETTLED", r.json().get("status"))
    r = client.post(
        f"/api/v1/payments/{payment_id}/refunds", headers=headers, json={"amount": "100.00"}
    )
    check("partial refund", r.status_code == 201 and r.json()["status"] == "COMPLETED", r.json().get("status"))
    r = client.get(f"/api/v1/payments/{payment_id}", headers=headers)
    check("payment PARTIALLY_REFUNDED", r.json()["status"] == "PARTIALLY_REFUNDED", r.json()["status"])

    r = client.post(
        "/api/v1/payments",
        headers=headers,
        json={
            "source_account_id": alice["id"],
            "amount": "100.00",
            "currency": "BRL",
            "provider_code": "simulated_fast",
            "metadata": {"simulate": "DECLINED"},
        },
    )
    check("declined payment", r.status_code == 201 and r.json()["status"] == "REJECTED", r.json().get("status"))

    print("\n== webhook ==")
    from ledgercore.shared.security import sign_payload

    payload = {
        "event_id": f"evt-{uuid.uuid4().hex[:10]}",
        "event_type": "payment.settled",
        "data": {"payment_reference": "does-not-exist"},
    }
    import json as _json

    raw = _json.dumps(payload).encode()
    signature = sign_payload(raw, settings.webhook_secret_current)
    r = client.post(
        "/api/v1/webhooks/simulated_fast",
        content=raw,
        headers={"Content-Type": "application/json", "X-Webhook-Signature": signature},
    )
    check("valid webhook accepted", r.status_code == 200 and r.json()["processed"] is True, str(r.json()))
    r = client.post(
        "/api/v1/webhooks/simulated_fast",
        content=raw,
        headers={"Content-Type": "application/json", "X-Webhook-Signature": signature},
    )
    check("duplicate webhook detected", r.status_code == 200 and r.json()["duplicate"] is True)
    r = client.post(
        "/api/v1/webhooks/simulated_fast",
        content=raw,
        headers={"Content-Type": "application/json", "X-Webhook-Signature": "t=1,v1=deadbeef"},
    )
    check("invalid signature rejected", r.status_code == 422, r.json()["error"]["code"])

    print("\n== FX ==")
    r = client.post(
        "/api/v1/exchange/quotes",
        headers=headers,
        json={"source_currency": "BRL", "target_currency": "USD", "source_amount": "1000.00"},
    )
    check("POST /exchange/quotes", r.status_code == 201, f"{r.status_code} {r.text[:120]}")
    quote = r.json()
    r = client.post(
        "/api/v1/exchange/conversions",
        headers=headers,
        json={
            "quote_id": quote["quote_id"],
            "source_account_id": alice["id"],
            "target_account_id": usd["id"],
        },
    )
    check("POST /exchange/conversions", r.status_code == 201, f"{r.status_code} {r.text[:150]}")
    r.json()

    r = client.get(f"/api/v1/accounts/{usd['id']}/balance", headers=headers)
    check(
        "USD account credited",
        Decimal(r.json()["ledger_balance"]) > 0,
        r.json()["ledger_balance"],
    )

    print("\n== reconciliation ==")
    from datetime import timedelta

    from ledgercore.shared.database.base import utcnow

    now = utcnow()
    r = client.post(
        "/api/v1/reconciliation/runs",
        headers=headers,
        json={
            "source_type": "PAYMENT_PROVIDER",
            "period_start": (now - timedelta(days=1)).isoformat(),
            "period_end": (now + timedelta(days=1)).isoformat(),
            "provider_code": "simulated_fast",
            "records": [
                {
                    "external_reference": "no-such-payment",
                    "amount": "50.00",
                    "currency": "BRL",
                    "occurred_at": now.isoformat(),
                }
            ],
        },
    )
    check("POST /reconciliation/runs", r.status_code == 201, f"{r.status_code} {r.text[:150]}")
    run = r.json()
    check(
        "reconciliation detects MISSING_INTERNAL",
        run["missing_internal_count"] >= 1,
        str(run["summary"]),
    )

    print("\n== risk ==")
    r = client.get("/api/v1/risk/assessments", headers=headers)
    check("GET /risk/assessments", r.status_code == 200)
    r = client.get("/api/v1/risk/rules", headers=headers)
    check("GET /risk/rules", r.status_code == 200 and len(r.json()) >= 8, str(len(r.json())))

    print("\n== reports ==")
    r = client.get("/api/v1/reports/transactions", headers=headers)
    check("GET /reports/transactions", r.status_code == 200, f"total={r.json().get('total_transactions')}")
    r = client.get("/api/v1/reports/balances", headers=headers)
    check("GET /reports/balances", r.status_code == 200, r.json().get("total_ledger_balance"))
    r = client.get("/api/v1/reports/fees", headers=headers)
    check("GET /reports/fees", r.status_code == 200)
    r = client.get("/api/v1/reports/operations", headers=headers)
    check("GET /reports/operations", r.status_code == 200)

    print("\n== audit ==")
    r = client.get("/api/v1/audit/logs", headers=headers)
    check("GET /audit/logs", r.status_code == 200 and r.json()["meta"]["total"] > 0, str(r.json()["meta"]))
    r = client.get("/api/v1/audit/verify", headers=headers)
    check("audit chain valid", r.status_code == 200 and r.json()["valid"] is True, str(r.json())[:120])

    print("\n== admin ==")
    r = client.get("/api/v1/admin/integrity/ledger", headers=headers)
    check("ledger integrity endpoint", r.status_code == 200 and r.json()["ok"] is True, str(r.json()))
    r = client.get("/api/v1/admin/integrity/balances", headers=headers)
    check("balance/ledger consistency", r.status_code == 200 and r.json()["consistent"] is True, str(r.json())[:150])
    r = client.get("/api/v1/admin/operations", headers=headers)
    check("operations endpoint", r.status_code == 200)

    print("\n== authorization ==")
    r = client.get("/api/v1/accounts")
    check("unauthenticated -> 401", r.status_code == 401, r.status_code and str(r.status_code))
    r = client.get("/api/v1/accounts", headers={"Authorization": "Bearer invalid.token.here"})
    check("invalid token -> 401", r.status_code == 401)

    print("\n== isolation ==")
    email2 = f"e2e-other-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post(
        "/api/v1/auth/register",
        json={"email": email2, "password": "Str0ngPassw0rd!", "full_name": "Other Tenant"},
    )
    other_headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = client.get("/api/v1/accounts", headers=other_headers)
    check("no organization context -> 403", r.status_code == 403, r.json()["error"]["code"])
    r = client.get(f"/api/v1/accounts/{alice['id']}", headers=other_headers)
    check("cross-tenant access denied", r.status_code in (403, 404), str(r.status_code))

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    total = len(CHECKS)
    print(f"\n===== {passed}/{total} checks passed =====")
    if passed != total:
        print("\nFailures:")
        for label, ok, detail in CHECKS:
            if not ok:
                print(f"  - {label}: {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())



