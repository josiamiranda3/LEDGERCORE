"""Locust load profile for LEDGERCORE.

Workload mix approximates a real fintech back office:

* reads dominate (balance, statement, transaction history) — 65% of requests,
* transfers with an idempotency key — 20%,
* payment creation — 10%,
* analytics/reporting — 5%.

Run headless against a locally running API::

    locust -f tests/performance/locustfile.py --headless -u 20 -r 5 -t 60s \
           --host http://127.0.0.1:8000

Every simulated user provisions its own tenant on start, so the run is
self-contained and does not depend on pre-seeded data.
"""

from __future__ import annotations

import random
import uuid
from decimal import Decimal

from locust import HttpUser, between, events, task


class LedgerCoreUser(HttpUser):
    """A back-office operator exercising the read and write paths."""

    wait_time = between(0.05, 0.25)

    def on_start(self) -> None:
        self.account_ids: list[str] = []
        self.transaction_ids: list[str] = []
        self.headers: dict[str, str] = {}
        self._provision()

    # ------------------------------------------------------------- provisioning
    def _provision(self) -> None:
        email = f"load-{uuid.uuid4().hex[:12]}@example.com"
        with self.client.post(
            "/api/v1/auth/register",
            json={
                "email": email,
                "password": "Str0ngPassw0rd!",
                "full_name": "Load Test Operator",
            },
            name="POST /auth/register",
            catch_response=True,
        ) as response:
            if response.status_code != 201:
                response.failure(f"register failed: {response.status_code}")
                return
            token = response.json()["access_token"]
        self.headers = {"Authorization": f"Bearer {token}"}

        slug = f"load-{uuid.uuid4().hex[:10]}"
        with self.client.post(
            "/api/v1/organizations",
            headers=self.headers,
            json={
                "slug": slug,
                "legal_name": "Load Test Tenant",
                "organization_type": "FINTECH",
                "country_code": "BR",
                "functional_currency": "BRL",
            },
            name="POST /organizations",
            catch_response=True,
        ) as response:
            if response.status_code != 201:
                response.failure(f"organization failed: {response.status_code}")
                return
            organization_id = response.json()["id"]

        # Re-login bound to the tenant so the token carries the org context.
        with self.client.post(
            "/api/v1/auth/login",
            json={
                "email": email,
                "password": "Str0ngPassw0rd!",
                "organization_id": organization_id,
            },
            name="POST /auth/login",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"login failed: {response.status_code}")
                return
            self.headers = {"Authorization": f"Bearer {response.json()['access_token']}"}

        for label in ("Load A", "Load B", "Load C"):
            with self.client.post(
                "/api/v1/accounts",
                headers=self.headers,
                json={
                    "display_name": label,
                    "account_type": "CHECKING",
                    "currency": "BRL",
                    "per_transaction_limit": "100000.00",
                },
                name="POST /accounts",
                catch_response=True,
            ) as response:
                if response.status_code == 201:
                    self.account_ids.append(response.json()["id"])
                else:
                    response.failure(f"account failed: {response.status_code}")

        # Fund the first account so transfers can succeed.
        if self.account_ids:
            self.client.post(
                "/api/v1/deposits",
                headers=self.headers,
                json={
                    "account_id": self.account_ids[0],
                    "amount": "100000.00",
                    "currency": "BRL",
                },
                name="POST /deposits",
            )
            if len(self.account_ids) > 1:
                self.client.post(
                    "/api/v1/deposits",
                    headers=self.headers,
                    json={
                        "account_id": self.account_ids[1],
                        "amount": "50000.00",
                        "currency": "BRL",
                    },
                    name="POST /deposits",
                )

    # ------------------------------------------------------------------- reads
    @task(20)
    def read_balance(self) -> None:
        if not self.account_ids:
            return
        account_id = random.choice(self.account_ids)
        self.client.get(
            f"/api/v1/accounts/{account_id}/balance",
            headers=self.headers,
            name="GET /accounts/{id}/balance",
        )

    @task(12)
    def read_statement(self) -> None:
        if not self.account_ids:
            return
        account_id = random.choice(self.account_ids)
        self.client.get(
            f"/api/v1/accounts/{account_id}/statement",
            headers=self.headers,
            params={"page_size": 25},
            name="GET /accounts/{id}/statement",
        )

    @task(10)
    def read_transactions(self) -> None:
        self.client.get(
            "/api/v1/transactions",
            headers=self.headers,
            params={"page_size": 25},
            name="GET /transactions",
        )

    @task(6)
    def read_ledger(self) -> None:
        self.client.get(
            "/api/v1/ledger/journals",
            headers=self.headers,
            params={"page_size": 25},
            name="GET /ledger/journals",
        )

    @task(5)
    def read_accounts(self) -> None:
        self.client.get(
            "/api/v1/accounts",
            headers=self.headers,
            params={"page_size": 25},
            name="GET /accounts",
        )

    # ------------------------------------------------------------------ writes
    @task(20)
    def create_transfer(self) -> None:
        if len(self.account_ids) < 2:
            return
        source, destination = random.sample(self.account_ids, 2)
        amount = Decimal(random.choice(["1.00", "5.50", "25.00", "100.00", "999.99"]))
        with self.client.post(
            "/api/v1/transfers",
            headers={**self.headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "source_account_id": source,
                "destination_account_id": destination,
                "amount": f"{amount:.2f}",
                "currency": "BRL",
            },
            name="POST /transfers",
            catch_response=True,
        ) as response:
            if response.status_code == 201:
                self.transaction_ids.append(response.json()["id"])
                response.success()
            elif response.status_code == 422:
                # Business rejection (limit/insufficient funds) is a valid
                # outcome under load and must not be counted as an error.
                response.success()
            else:
                response.failure(f"transfer failed: {response.status_code}")

    @task(10)
    def create_payment(self) -> None:
        if not self.account_ids:
            return
        account_id = random.choice(self.account_ids)
        with self.client.post(
            "/api/v1/payments",
            headers=self.headers,
            json={
                "source_account_id": account_id,
                "amount": "10.00",
                "currency": "BRL",
                "provider_code": "simulated_fast",
            },
            name="POST /payments",
            catch_response=True,
        ) as response:
            if response.status_code in (201, 422):
                response.success()
            else:
                response.failure(f"payment failed: {response.status_code}")

    # -------------------------------------------------------------- analytics
    @task(5)
    def read_report(self) -> None:
        self.client.get(
            "/api/v1/reports/transactions",
            headers=self.headers,
            params={"currency": "BRL"},
            name="GET /reports/transactions",
        )

    @task(3)
    def read_health(self) -> None:
        self.client.get("/health", name="GET /health")


@events.test_start.add_listener
def _on_start(environment, **_kwargs) -> None:
    print("LEDGERCORE load test starting")


@events.test_stop.add_listener
def _on_stop(environment, **_kwargs) -> None:
    stats = environment.stats.total
    print(
        f"\nLEDGERCORE load test finished: "
        f"{stats.num_requests} requests, "
        f"{stats.num_failures} failures, "
        f"p50={stats.get_response_time_percentile(0.50)}ms, "
        f"p95={stats.get_response_time_percentile(0.95)}ms, "
        f"p99={stats.get_response_time_percentile(0.99)}ms, "
        f"RPS={stats.total_rps:.2f}"
    )
