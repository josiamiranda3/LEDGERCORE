"""Diagnose the multi-worker anomaly: report status codes and error bodies."""

from __future__ import annotations

import collections
import time
import uuid

import httpx

BASE = "http://127.0.0.1:8000"


def provision() -> tuple[str, str]:
    client = httpx.Client(timeout=30.0)
    email = f"diag-{uuid.uuid4().hex[:10]}@example.com"
    registered = client.post(
        f"{BASE}/api/v1/auth/register",
        json={"email": email, "password": "Str0ngPassw0rd!", "full_name": "Diag"},
    )
    headers = {"Authorization": f"Bearer {registered.json()['access_token']}"}
    organization = client.post(
        f"{BASE}/api/v1/organizations",
        headers=headers,
        json={
            "slug": f"diag-{uuid.uuid4().hex[:8]}",
            "legal_name": "Diag",
            "organization_type": "FINTECH",
            "country_code": "BR",
            "functional_currency": "BRL",
        },
    )
    login = client.post(
        f"{BASE}/api/v1/auth/login",
        json={
            "email": email,
            "password": "Str0ngPassw0rd!",
            "organization_id": organization.json()["id"],
        },
    )
    token = login.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    account = client.post(
        f"{BASE}/api/v1/accounts",
        headers=headers,
        json={"display_name": "Diag A", "account_type": "CHECKING", "currency": "BRL"},
    )
    client.close()
    return account.json()["id"], token


def main() -> None:
    account_id, token = provision()
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{BASE}/api/v1/accounts/{account_id}/balance"

    codes: collections.Counter = collections.Counter()
    bodies: dict[int, str] = {}
    with httpx.Client(timeout=30.0) as client:
        started = time.perf_counter()
        for _ in range(200):
            try:
                response = client.get(url, headers=headers)
                codes[response.status_code] += 1
                bodies.setdefault(response.status_code, response.text[:200])
            except Exception as exc:
                codes[f"EXC:{type(exc).__name__}"] += 1
        elapsed = time.perf_counter() - started

    print(f"200 sequential requests in {elapsed:.2f}s -> {200 / elapsed:.1f} rps")
    for code, count in codes.items():
        print(f"  status {code}: {count}")
        if code != 200:
            print(f"    body: {bodies.get(code, '')}")


if __name__ == "__main__":
    main()
