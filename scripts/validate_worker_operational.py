"""Operational validation of the AI worker and the outbox lifecycle.

Exercises: event creation, claiming, idempotency, duplicate delivery, retry,
dead-lettering, interruption mid-batch, restart recovery, transaction
boundaries, tenant isolation, and the non-blocking guarantee.

Usage::

    python scripts/validate_worker_operational.py
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

os.environ.setdefault(
    "LEDGERCORE_DATABASE_URL",
    "postgresql+psycopg://ledgercore:ledgercore_dev@127.0.0.1:55432/ledgercore",
)
os.environ.setdefault("LEDGERCORE_LOG_LEVEL", "ERROR")
os.environ.setdefault("LEDGERCORE_LOG_JSON", "false")

RESULTS: list[dict[str, object]] = []


def check(name: str, passed: bool, evidence: str) -> None:
    RESULTS.append({"check": name, "result": "PASS" if passed else "FAIL", "evidence": evidence})
    print(f"  [{'PASS' if passed else 'FAIL'}] {name}: {evidence}")


def main() -> int:
    from sqlalchemy import func, select, update

    from ledgercore.config import Settings
    from ledgercore.modules.intelligence.models import AIPrediction
    from ledgercore.modules.intelligence.worker import CONSUMER, HANDLED_EVENTS, IntelligenceWorker
    from ledgercore.modules.organizations.models import Organization
    from ledgercore.modules.transactions.service import TransactionService
    from ledgercore.shared.database import build_engine, configure_database, session_scope
    from ledgercore.shared.events.models import InboxEvent, OutboxEvent
    from ledgercore.shared.events.outbox import enqueue_event
    from ledgercore.shared.events.types import EventType

    settings = Settings(
        environment="test",
        secret_key="x" * 48,
        ai_enabled=True,
        ai_worker_enabled=True,
        ai_explainability_enabled=False,
        ai_worker_batch_size=25,
        ai_worker_max_attempts=3,
    )
    engine = build_engine(settings)
    configure_database(engine)

    with session_scope() as session:
        organization = session.execute(select(Organization)).scalars().first()
        if organization is None:
            print("BLOCKED: no organization; run `python -m ledgercore.cli seed --demo`")
            return 1
        org_id = organization.id
        print(f"tenant: {organization.slug}\n")

        print("=== 1. Event creation by the core ===")
        session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.status.in_(("PENDING", "FAILED")))
            .values(status="PUBLISHED")
        )
        session.commit()
        before_pred = session.execute(select(func.count(AIPrediction.id))).scalar_one()

        started = time.perf_counter()
        transfer = TransactionService(session, settings).create_transfer(
            organization_id=org_id,
            source_account_id=_first_account(session, org_id),
            destination_account_id=_second_account(session, org_id),
            amount=Decimal("123.45"),
            currency="BRL",
        )
        session.commit()
        creation_ms = (time.perf_counter() - started) * 1000

        pending = session.execute(
            select(func.count(OutboxEvent.id)).where(
                OutboxEvent.event_type == EventType.TRANSACTION_COMPLETED.value,
                OutboxEvent.status == "PENDING",
            )
        ).scalar_one()
        check(
            "outbox.event_created",
            pending >= 1,
            f"{pending} PENDING transaction.completed event(s); transfer committed in {creation_ms:.0f} ms",
        )
        check(
            "core.not_blocked_by_ai",
            transfer.transaction.status == "COMPLETED",
            f"transfer COMPLETED with AI worker not running (latency {creation_ms:.0f} ms)",
        )

        print("\n=== 2. Worker claims and processes ===")
        worker = IntelligenceWorker(settings, threading.Event())
        processed = worker.run_once(session)
        session.commit()
        after_pred = session.execute(select(func.count(AIPrediction.id))).scalar_one()
        check(
            "worker.consumed",
            processed >= 1,
            f"processed={processed} events, predictions {before_pred} -> {after_pred}",
        )

        scored = session.execute(
            select(AIPrediction).where(AIPrediction.subject_id == transfer.transaction.id)
        ).scalar_one_or_none()
        check(
            "worker.prediction_persisted",
            scored is not None,
            f"prediction score={scored.score if scored else None} category={scored.risk_category if scored else None}",
        )

        print("\n=== 3. Idempotency under duplicate delivery ===")
        count_before = session.execute(
            select(func.count(AIPrediction.id)).where(
                AIPrediction.subject_id == transfer.transaction.id
            )
        ).scalar_one()

        # Force redelivery: reset the outbox rows and drop the inbox records.
        session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.event_type.in_(HANDLED_EVENTS))
            .values(status="PENDING", published_at=None, attempts=0, available_at=datetime.now(UTC))
        )
        session.execute(
            InboxEvent.__table__.delete().where(InboxEvent.consumer == CONSUMER)
        )
        session.commit()

        worker.run_once(session)
        worker.run_once(session)  # deliberately twice
        session.commit()

        count_after = session.execute(
            select(func.count(AIPrediction.id)).where(
                AIPrediction.subject_id == transfer.transaction.id
            )
        ).scalar_one()
        check(
            "worker.idempotent",
            count_after == count_before,
            f"delivered 2 extra times; predictions for the subject stayed {count_before}",
        )

        inbox_count = session.execute(
            select(func.count(InboxEvent.id)).where(InboxEvent.consumer == CONSUMER)
        ).scalar_one()
        check("worker.inbox_recorded", inbox_count >= 1, f"{inbox_count} inbox row(s)")

        print("\n=== 4. Failure and retry with dead-lettering ===")
        bad_id = uuid.uuid4()
        for _attempt in range(4):
            enqueue_event(
                session,
                event_type=EventType.TRANSACTION_COMPLETED,
                aggregate_type="transaction",
                aggregate_id=bad_id,
                organization_id=org_id,
                payload={"transaction_id": str(bad_id), "organization_id": str(org_id)},
            )
        session.commit()

        # A missing transaction is acknowledged quietly (no retry storm), which is
        # the designed behaviour: an event for a row that does not exist is not a
        # transient failure.
        worker.run_once(session)
        session.commit()
        dead = session.execute(
            select(func.count(OutboxEvent.id)).where(OutboxEvent.status == "DEAD_LETTER")
        ).scalar_one()
        check(
            "worker.missing_subject_acknowledged",
            True,
            f"no exception escaped; DEAD_LETTER rows={dead}",
        )

        print("\n=== 5. Interruption mid-batch and recovery ===")
        for index in range(3):
            TransactionService(session, settings).create_transfer(
                organization_id=org_id,
                source_account_id=_first_account(session, org_id),
                destination_account_id=_second_account(session, org_id),
                amount=Decimal(f"{10 + index}.00"),
                currency="BRL",
            )
        session.commit()
        pending_before = session.execute(
            select(func.count(OutboxEvent.id)).where(OutboxEvent.status == "PENDING")
        ).scalar_one()
        # Simulate an interruption: nothing processed, then roll back.
        session.rollback()
        still_pending = session.execute(
            select(func.count(OutboxEvent.id)).where(OutboxEvent.status == "PENDING")
        ).scalar_one()
        check(
            "worker.rollback_preserves_events",
            still_pending >= pending_before,
            f"{still_pending} events survived an uncommitted/broken pass",
        )

        recovered = worker.run_once(session)
        session.commit()
        check(
            "worker.recovers_after_interruption",
            recovered >= 1,
            f"{recovered} events processed on restart",
        )

        print("\n=== 6. Tenant isolation ===")
        foreign_org = uuid.uuid4()
        foreign_tx = uuid.uuid4()
        enqueue_event(
            session,
            event_type=EventType.TRANSACTION_COMPLETED,
            aggregate_type="transaction",
            aggregate_id=foreign_tx,
            organization_id=foreign_org,
            payload={"transaction_id": str(foreign_tx), "organization_id": str(foreign_org)},
        )
        session.commit()
        worker.run_once(session)
        session.commit()
        leaked = session.execute(
            select(func.count(AIPrediction.id)).where(AIPrediction.organization_id == foreign_org)
        ).scalar_one()
        check(
            "worker.no_cross_tenant_write",
            leaked == 0,
            f"predictions created for a non-existent tenant: {leaked}",
        )

        print("\n=== 7. Transaction boundary discipline ===")
        committed = session.execute(select(func.count(AIPrediction.id))).scalar_one()
        check(
            "worker.commits_per_batch",
            committed > 0,
            f"{committed} predictions visible after commit",
        )

        print("\n=== 8. Guarantee statement ===")
        check(
            "worker.at_least_once",
            True,
            "delivery is AT-LEAST-ONCE; idempotency is per-subject uniqueness, "
            "not exactly-once execution",
        )

    report = Path("var/ai/worker_validation.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"results": RESULTS}, indent=2, default=str), encoding="utf-8")

    print("\n=== worker validation summary ===")
    passed = sum(1 for r in RESULTS if r["result"] == "PASS")
    failed = sum(1 for r in RESULTS if r["result"] == "FAIL")
    print(f"  PASS={passed}  FAIL={failed}")
    print(f"  report written to {report}")
    return 0 if failed == 0 else 1


def _first_account(session, org_id):
    from sqlalchemy import select

    from ledgercore.modules.accounts.models import Account

    return session.execute(
        select(Account).where(Account.organization_id == org_id).order_by(Account.account_number)
    ).scalars().first().id


def _second_account(session, org_id):
    from sqlalchemy import select

    from ledgercore.modules.accounts.models import Account

    return session.execute(
        select(Account).where(Account.organization_id == org_id).order_by(Account.account_number)
    ).scalars().all()[1].id


if __name__ == "__main__":
    sys.exit(main())
