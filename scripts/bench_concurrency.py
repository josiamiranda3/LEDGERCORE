"""Concurrency scaling probe.

The single-request baseline is ~9 ms. This script measures how latency and
throughput degrade as concurrent clients increase, which tells you whether the
bottleneck is the database, the connection pool, or the Python process itself.

Usage::

    python scripts/bench_concurrency.py

Requires the API to be running on 127.0.0.1:8000.
"""

from __future__ import annotations

import statistics
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

BASE = "http://127.0.0.1:8000"
DURATION_SECONDS = 5.0


def provision() -> tuple[str, str]:
    """Create a tenant with one funded account; return (account_id, token)."""
    client = httpx.Client(timeout=30.0)
    email = f"scale-{uuid.uuid4().hex[:10]}@example.com"
    registered = client.post(
        f"{BASE}/api/v1/auth/register",
        json={"email": email, "password": "Str0ngPassw0rd!", "full_name": "Scale"},
    )
    headers = {"Authorization": f"Bearer {registered.json()['access_token']}"}
    organization = client.post(
        f"{BASE}/api/v1/organizations",
        headers=headers,
        json={
            "slug": f"scale-{uuid.uuid4().hex[:8]}",
            "legal_name": "Scale",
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
        json={"display_name": "Scale A", "account_type": "CHECKING", "currency": "BRL"},
    )
    account_id = account.json()["id"]
    client.post(
        f"{BASE}/api/v1/deposits",
        headers=headers,
        json={"account_id": account_id, "amount": "100000.00", "currency": "BRL"},
    )
    client.close()
    return account_id, token


def worker(account_id: str, token: str, stop_at: float, latencies: list[float]) -> int:
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{BASE}/api/v1/accounts/{account_id}/balance"
    completed = 0
    with httpx.Client(timeout=30.0) as client:
        while time.perf_counter() < stop_at:
            started = time.perf_counter()
            try:
                response = client.get(url, headers=headers)
                if response.status_code == 200:
                    completed += 1
            except Exception:
                pass
            latencies.append((time.perf_counter() - started) * 1000)
    return completed


def run_step(account_id: str, token: str, concurrency: int) -> tuple[float, float, float, float]:
    latencies: list[float] = []
    stop_at = time.perf_counter() + DURATION_SECONDS
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [
            pool.submit(worker, account_id, token, stop_at, latencies)
            for _ in range(concurrency)
        ]
        completed = sum(f.result() for f in futures)
    latencies.sort()
    if not latencies:
        return 0.0, 0.0, 0.0, 0.0
    p50 = statistics.median(latencies)
    p95 = latencies[int(len(latencies) * 0.95) - 1]
    return completed / DURATION_SECONDS, p50, p95, max(latencies)


def main() -> None:
    account_id, token = provision()
    print(f"provisioned account {account_id[:8]}...\n")
    print(f"{'clients':>8} {'rps':>9} {'p50 ms':>9} {'p95 ms':>9} {'max ms':>9}")
    print("-" * 48)
    for concurrency in (1, 2, 4, 8, 16, 32):
        rps, p50, p95, max_ms = run_step(account_id, token, concurrency)
        print(f"{concurrency:>8} {rps:>9.1f} {p50:>9.1f} {p95:>9.1f} {max_ms:>9.1f}")


if __name__ == "__main__":
    main()
