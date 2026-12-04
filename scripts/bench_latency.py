"""Latency baseline probe: isolates per-request overhead by endpoint.

Measures single-client (no concurrency) latency for representative endpoints so
that the load-test numbers can be interpreted: a p50 of ~90 ms for a trivial
read means the overhead is in middleware, not in the query.
"""

from __future__ import annotations

import statistics
import time
import uuid

import httpx

BASE = "http://127.0.0.1:8000"


def _timings(client: httpx.Client, url: str, *, n: int = 50, headers=None) -> list[float]:
    samples: list[float] = []
    for _ in range(n):
        started = time.perf_counter()
        client.get(url, headers=headers)
        samples.append((time.perf_counter() - started) * 1000)
    return samples


def _report(label: str, samples: list[float]) -> None:
    print(
        f"{label:26s} p50={statistics.median(samples):7.2f}ms "
        f"mean={statistics.mean(samples):7.2f}ms "
        f"min={min(samples):7.2f}ms max={max(samples):7.2f}ms"
    )


def main() -> None:
    client = httpx.Client(timeout=30.0)

    _report("GET /health", _timings(client, f"{BASE}/health", n=30))
    _report("GET /metrics", _timings(client, f"{BASE}/metrics", n=30))

    email = f"bench-{uuid.uuid4().hex[:10]}@example.com"
    registered = client.post(
        f"{BASE}/api/v1/auth/register",
        json={"email": email, "password": "Str0ngPassw0rd!", "full_name": "Bench"},
    )
    headers = {"Authorization": f"Bearer {registered.json()['access_token']}"}
    slug = f"bench-{uuid.uuid4().hex[:8]}"
    organization = client.post(
        f"{BASE}/api/v1/organizations",
        headers=headers,
        json={
            "slug": slug,
            "legal_name": "Bench",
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
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    account = client.post(
        f"{BASE}/api/v1/accounts",
        headers=headers,
        json={"display_name": "Bench A", "account_type": "CHECKING", "currency": "BRL"},
    )
    account_id = account.json()["id"]

    _report(
        "GET /accounts/{id}/balance",
        _timings(client, f"{BASE}/api/v1/accounts/{account_id}/balance", n=50, headers=headers),
    )
    _report(
        "GET /accounts/{id}/statement",
        _timings(client, f"{BASE}/api/v1/accounts/{account_id}/statement", n=30, headers=headers),
    )
    _report(
        "GET /transactions",
        _timings(client, f"{BASE}/api/v1/transactions", n=30, headers=headers),
    )
    _report(
        "GET /ledger/journals",
        _timings(client, f"{BASE}/api/v1/ledger/journals", n=30, headers=headers),
    )

    client.close()


if __name__ == "__main__":
    main()
