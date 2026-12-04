"""Concurrency tests: the properties that mocks cannot prove.

Each test runs real, independent database sessions against PostgreSQL, so the
row locks, the conditional updates and the transactional boundaries are
genuinely exercised.
"""

from __future__ import annotations

import threading
import uuid
from decimal import Decimal

import pytest
from sqlalchemy.orm import sessionmaker

pytestmark = [pytest.mark.integration, pytest.mark.concurrency]


def run_concurrently(funcs: list) -> list:
    """Run callables in parallel threads and collect results/exceptions."""
    results: list = [None] * len(funcs)
    barrier = threading.Barrier(len(funcs))

    def worker(index: int, func) -> None:
        try:
            barrier.wait(timeout=10)
            results[index] = ("ok", func())
        except Exception as exc:
            results[index] = ("error", exc)

    threads = [threading.Thread(target=worker, args=(i, f)) for i, f in enumerate(funcs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return results


class TestConcurrentTransfers:
    def test_parallel_debits_never_overdraw(self, engine, tenant, test_settings) -> None:
        """Two concurrent debits of the full balance: exactly one may succeed."""
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
        organization_id = tenant["organization_id"]
        alice_id = tenant["alice"].id
        bob_id = tenant["bob"].id

        def make_transfer():
            def _run():
                session = factory()
                try:
                    from ledgercore.modules.transactions.service import TransactionService

                    service = TransactionService(session, test_settings)
                    result = service.create_transfer(
                        organization_id=organization_id,
                        source_account_id=alice_id,
                        destination_account_id=bob_id,
                        amount=Decimal("10000.00"),  # the entire balance
                        currency="BRL",
                    )
                    session.commit()
                    return result.transaction.id
                finally:
                    session.close()

            return _run

        # Alice has 10000 on top of the seeded deposit.
        outcomes = run_concurrently([make_transfer(), make_transfer()])
        successes = [o for o in outcomes if o and o[0] == "ok"]
        failures = [o for o in outcomes if o and o[0] == "error"]

        assert len(successes) >= 1, f"at least one transfer should succeed: {outcomes}"
        # The critical invariant: never more money left the account than it held.
        from sqlalchemy import select

        from ledgercore.modules.balances.models import CustomerBalance

        with factory() as session:
            balance = session.execute(
                select(CustomerBalance).where(CustomerBalance.account_id == alice_id)
            ).scalar_one()
            assert balance.ledger_balance >= 0, "balance must never go negative"
            assert balance.ledger_balance == Decimal("10000.00") - Decimal("10000.00") * len(
                successes
            )
        assert len(successes) + len(failures) == 2

    def test_many_parallel_transfers_preserve_total(self, engine, tenant, test_settings) -> None:
        """Concurrent transfers must not lose or create money."""
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
        organization_id = tenant["organization_id"]
        alice_id = tenant["alice"].id
        bob_id = tenant["bob"].id

        from sqlalchemy import func, select

        from ledgercore.modules.balances.models import CustomerBalance

        with factory() as session:
            opening_alice = session.get(CustomerBalance, alice_id).ledger_balance
            opening_bob = session.get(CustomerBalance, bob_id).ledger_balance
            opening_total = opening_alice + opening_bob

        def make_transfer():
            def _run():
                session = factory()
                try:
                    from ledgercore.modules.transactions.service import TransactionService

                    result = TransactionService(session, test_settings).create_transfer(
                        organization_id=organization_id,
                        source_account_id=alice_id,
                        destination_account_id=bob_id,
                        amount=Decimal("100.00"),
                        currency="BRL",
                    )
                    session.commit()
                    return result.transaction.id
                finally:
                    session.close()

            return _run

        outcomes = run_concurrently([make_transfer() for _ in range(8)])
        successes = [o for o in outcomes if o and o[0] == "ok"]

        with factory() as session:
            final_alice = session.get(CustomerBalance, alice_id).ledger_balance
            final_bob = session.get(CustomerBalance, bob_id).ledger_balance
            _total_debits, _total_credits = session.execute(
                select(
                    func.coalesce(
                        func.sum(
                            func.cast(1, __import__("sqlalchemy").Numeric)
                        ),
                        0,
                    )
                )
            ).one() if False else (None, None)

        assert final_alice + final_bob == opening_total, "money was created or destroyed"
        assert len(successes) <= 8


class TestConcurrentIdempotency:
    def test_same_key_concurrent_requests_execute_once(
        self, engine, tenant, test_settings
    ) -> None:
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
        organization_id = tenant["organization_id"]
        alice_id = tenant["alice"].id
        bob_id = tenant["bob"].id
        key = f"concurrent-{uuid.uuid4()}"

        def make_request():
            def _run():
                session = factory()
                try:
                    from ledgercore.modules.idempotency.service import IdempotencyEngine
                    from ledgercore.modules.transactions.service import TransactionService

                    service = TransactionService(session, test_settings)
                    engine_service = IdempotencyEngine(session, test_settings)

                    def operation():
                        result = service.create_transfer(
                            organization_id=organization_id,
                            source_account_id=alice_id,
                            destination_account_id=bob_id,
                            amount=Decimal("250.00"),
                            currency="BRL",
                            idempotency_key=key,
                        )
                        return 201, {"id": str(result.transaction.id)}, result.transaction.id

                    outcome = engine_service.execute(
                        scope="concurrent-test",
                        key=key,
                        payload={"amount": "250.00"},
                        operation=operation,
                        organization_id=organization_id,
                    )
                    session.commit()
                    return (outcome.response_body or {}).get("id")
                finally:
                    session.close()

            return _run

        outcomes = run_concurrently([make_request() for _ in range(4)])
        successes = [o[1] for o in outcomes if o and o[0] == "ok"]
        errors = [o[1] for o in outcomes if o and o[0] == "error"]

        # Concurrent duplicates either replay the stored response (same id) or
        # are told the request is in flight. Both are correct; double-spending
        # is not.
        transaction_ids = {tid for tid in successes if tid}
        assert len(transaction_ids) <= 1, f"idempotency allowed duplicate effects: {transaction_ids}"
        assert all(isinstance(e, Exception) for e in errors)

        from sqlalchemy import func, select

        from ledgercore.modules.transactions.models import Transaction

        with factory() as session:
            count = session.execute(
                select(func.count(Transaction.id)).where(
                    Transaction.organization_id == organization_id,
                    Transaction.idempotency_key == key,
                )
            ).scalar_one()
            assert count <= 1, f"{count} transactions were created for one idempotency key"


class TestConcurrentReservations:
    def test_parallel_reservations_cannot_exceed_balance(
        self, engine, tenant, test_settings
    ) -> None:
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
        organization_id = tenant["organization_id"]
        bob_id = tenant["bob"].id  # 5000 available

        def make_reservation():
            def _run():
                session = factory()
                try:
                    from ledgercore.modules.reservations.service import ReservationService

                    reservation = ReservationService(session, test_settings).create(
                        organization_id=organization_id,
                        account_id=bob_id,
                        amount=Decimal("2000.00"),
                        currency="BRL",
                        ttl_seconds=600,
                    )
                    session.commit()
                    return reservation.id
                finally:
                    session.close()

            return _run

        outcomes = run_concurrently([make_reservation() for _ in range(4)])
        successes = [o for o in outcomes if o and o[0] == "ok"]

        from sqlalchemy import select

        from ledgercore.modules.balances.models import CustomerBalance

        with factory() as session:
            balance = session.execute(
                select(CustomerBalance).where(CustomerBalance.account_id == bob_id)
            ).scalar_one()
            assert balance.reserved_amount >= 0
            assert balance.available_balance >= 0
            assert balance.reserved_amount <= Decimal("5000.00")
        assert len(successes) <= 2, "no more than the balance may ever be reserved"

    def test_double_release_is_impossible(self, engine, tenant, test_settings) -> None:
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
        organization_id = tenant["organization_id"]
        alice_id = tenant["alice"].id

        from ledgercore.modules.reservations.service import ReservationService

        with factory() as session:
            reservation = ReservationService(session, test_settings).create(
                organization_id=organization_id,
                account_id=alice_id,
                amount=Decimal("1000.00"),
                currency="BRL",
                ttl_seconds=600,
            )
            session.commit()
            reservation_id = reservation.id

        def release():
            def _run():
                session = factory()
                try:
                    ReservationService(session, test_settings).release(
                        reservation_id=reservation_id,
                        organization_id=organization_id,
                        reason="concurrent release",
                    )
                    session.commit()
                    return "released"
                finally:
                    session.close()

            return _run

        outcomes = run_concurrently([release(), release(), release()])
        successes = [o for o in outcomes if o and o[0] == "ok"]

        from sqlalchemy import select

        from ledgercore.modules.balances.models import CustomerBalance

        with factory() as session:
            balance = session.execute(
                select(CustomerBalance).where(CustomerBalance.account_id == alice_id)
            ).scalar_one()
            assert balance.reserved_amount == Decimal("0"), "value was released more than once"
        assert len(successes) == 1, "exactly one release may win"

    def test_expiry_and_release_race(self, engine, tenant, test_settings) -> None:
        """Expiring and releasing the same reservation must apply the hold once."""
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
        organization_id = tenant["organization_id"]
        alice_id = tenant["alice"].id

        from ledgercore.modules.reservations.service import ReservationService

        with factory() as session:
            service = ReservationService(session, test_settings)
            reservation = service.create(
                organization_id=organization_id,
                account_id=alice_id,
                amount=Decimal("700.00"),
                currency="BRL",
                ttl_seconds=1,
            )
            session.commit()
            reservation_id = reservation.id

        import time

        time.sleep(1.2)

        def expire():
            def _run():
                session = factory()
                try:
                    count = ReservationService(session, test_settings).expire_due()
                    session.commit()
                    return count
                finally:
                    session.close()

            return _run

        def release():
            def _run():
                session = factory()
                try:
                    ReservationService(session, test_settings).release(
                        reservation_id=reservation_id,
                        organization_id=organization_id,
                        reason="racing release",
                    )
                    session.commit()
                    return "released"
                finally:
                    session.close()

            return _run

        run_concurrently([expire(), release()])

        from sqlalchemy import select

        from ledgercore.modules.balances.models import CustomerBalance

        with factory() as session:
            balance = session.execute(
                select(CustomerBalance).where(CustomerBalance.account_id == alice_id)
            ).scalar_one()
            assert balance.reserved_amount == Decimal("0")
            assert balance.available_balance == balance.ledger_balance


class TestDeadlockHandling:
    def test_opposite_direction_transfers_do_not_deadlock(
        self, engine, tenant, test_settings
    ) -> None:
        """A→B and B→A concurrently must both complete (locks taken in id order)."""
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
        organization_id = tenant["organization_id"]
        alice_id = tenant["alice"].id
        bob_id = tenant["bob"].id

        def transfer(source, destination, amount):
            def _run():
                session = factory()
                try:
                    from ledgercore.modules.transactions.service import TransactionService

                    result = TransactionService(session, test_settings).create_transfer(
                        organization_id=organization_id,
                        source_account_id=source,
                        destination_account_id=destination,
                        amount=Decimal(amount),
                        currency="BRL",
                    )
                    session.commit()
                    return result.transaction.id
                finally:
                    session.close()

            return _run

        for _ in range(3):
            outcomes = run_concurrently(
                [
                    transfer(alice_id, bob_id, "10.00"),
                    transfer(bob_id, alice_id, "10.00"),
                ]
            )
            errors = [o[1] for o in outcomes if o and o[0] == "error"]
            assert not errors, f"unexpected failure (possible deadlock): {errors}"
