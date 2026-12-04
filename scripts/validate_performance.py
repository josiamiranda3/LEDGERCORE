"""Performance and resource validation.

Measures real latencies for the financial core and the AI layer, in the same
process, against the same database, so the comparison is meaningful.

Records p50/p95/p99, throughput, memory and the effect of the AI layer on core
transaction latency.

Usage::

    python scripts/validate_performance.py
"""

from __future__ import annotations

import json
import os
import platform
import statistics
import sys
import time
import tracemalloc
from decimal import Decimal
from pathlib import Path

os.environ.setdefault(
    "LEDGERCORE_DATABASE_URL",
    "postgresql+psycopg://ledgercore:ledgercore_dev@127.0.0.1:55432/ledgercore",
)
os.environ.setdefault("LEDGERCORE_LOG_LEVEL", "ERROR")
os.environ.setdefault("LEDGERCORE_LOG_JSON", "false")

OUT: dict[str, object] = {}


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, round((pct / 100.0) * (len(ordered) - 1)))
    return ordered[index]


def summarize(label: str, values: list[float]) -> dict[str, float]:
    if not values:
        return {}
    payload = {
        "samples": len(values),
        "mean_ms": round(statistics.fmean(values), 2),
        "p50_ms": round(percentile(values, 50), 2),
        "p95_ms": round(percentile(values, 95), 2),
        "p99_ms": round(percentile(values, 99), 2),
        "min_ms": round(min(values), 2),
        "max_ms": round(max(values), 2),
    }
    print(
        f"  {label:34} n={payload['samples']:3} p50={payload['p50_ms']:7.2f} "
        f"p95={payload['p95_ms']:7.2f} p99={payload['p99_ms']:7.2f} "
        f"mean={payload['mean_ms']:7.2f} max={payload['max_ms']:7.2f}"
    )
    return payload


def main() -> int:
    import psutil
    from sqlalchemy import select

    from ledgercore.config import Settings
    from ledgercore.modules.accounts.models import Account
    from ledgercore.modules.intelligence.adapters import build_reader
    from ledgercore.modules.intelligence.fraud.service import FraudScoringService
    from ledgercore.modules.organizations.models import Organization
    from ledgercore.modules.transactions.service import TransactionService
    from ledgercore.shared.database import build_engine, configure_database, session_scope

    base = {
        "environment": "test",
        "secret_key": "x" * 48,
        "ai_enabled": True,
        "ai_worker_enabled": False,
        "ai_explainability_enabled": True,
    }
    ai_off = Settings(**{**base, "ai_enabled": False})
    ai_on = Settings(**base)

    engine = build_engine(ai_on)
    configure_database(engine)

    process = psutil.Process()
    environment = {
        "python": platform.python_version(),
        "platform": f"{platform.system()} {platform.release()}",
        "cpu_cores": psutil.cpu_count(logical=True),
        "cpu_physical": psutil.cpu_count(logical=False),
        "total_ram_gb": round(psutil.virtual_memory().total / (1024**3), 1),
        "postgres": "16.4 (127.0.0.1:55432)",
        "note": "Single-process measurement on a developer workstation. "
        "Not capacity planning data.",
    }
    print("=== Environment ===")
    for key, value in environment.items():
        print(f"  {key}: {value}")
    OUT["environment"] = environment

    with session_scope() as session:
        organization = session.execute(select(Organization)).scalars().first()
        if organization is None:
            print("BLOCKED: no organization; run `python -m ledgercore.cli seed --demo`")
            return 1
        org_id = organization.id
        accounts = list(
            session.execute(
                select(Account).where(Account.organization_id == org_id).order_by(Account.account_number)
            ).scalars()
        )
        if len(accounts) < 2:
            print("BLOCKED: need at least two accounts")
            return 1
        source, destination = accounts[0].id, accounts[1].id

        print("\n=== 0. Warm-up (excluded from all measurements) ===")
        # Without a warm-up the first batch absorbs connection setup, statement
        # caching and initial JIT-like costs, which produced a nonsensical
        # "-33% improvement from enabling AI" in the first run of this script.
        warm_off = TransactionService(session, ai_off)
        for _ in range(8):
            warm_off.create_transfer(
                organization_id=org_id,
                source_account_id=source,
                destination_account_id=destination,
                amount=Decimal("1.00"),
                currency="BRL",
            )
            session.commit()
        for _ in range(20):
            build_reader(session).account(org_id, source)
        print("  8 transfers + 20 reads discarded")

        print("\n=== 1. Core transfer latency with AI disabled ===")
        core_off: list[float] = []
        service = TransactionService(session, ai_off)
        for index in range(20):
            start = time.perf_counter()
            service.create_transfer(
                organization_id=org_id,
                source_account_id=source,
                destination_account_id=destination,
                amount=Decimal(f"{1 + index}.00"),
                currency="BRL",
            )
            core_off.append((time.perf_counter() - start) * 1000)
            session.commit()
        OUT["core_transfer_ai_off"] = summarize("transfer (AI off)", core_off)

        print("\n=== 2. Core transfer latency with AI enabled ===")
        core_on: list[float] = []
        service_on = TransactionService(session, ai_on)
        for index in range(20):
            start = time.perf_counter()
            service_on.create_transfer(
                organization_id=org_id,
                source_account_id=source,
                destination_account_id=destination,
                amount=Decimal(f"{2 + index}.00"),
                currency="BRL",
            )
            core_on.append((time.perf_counter() - start) * 1000)
            session.commit()
        OUT["core_transfer_ai_on"] = summarize("transfer (AI on)", core_on)

        delta = (
            (statistics.fmean(core_on) - statistics.fmean(core_off))
            / statistics.fmean(core_off)
            * 100
            if core_off
            else 0.0
        )
        OUT["core_latency_delta_pct"] = round(delta, 2)
        print(f"  -> AI layer impact on core transfer: {delta:+.1f}% (expected ~0)")

        print("\n=== 3. Core read latency (balance/account lookups) ===")
        reader = build_reader(session)
        reads: list[float] = []
        for _ in range(60):
            start = time.perf_counter()
            reader.account(org_id, source)
            reads.append((time.perf_counter() - start) * 1000)
        OUT["core_account_read"] = summarize("account read", reads)

        print("\n=== 4. Feature construction latency ===")
        from ledgercore.modules.intelligence.features.engineering import FeatureBuilder

        transactions = reader.transactions_for_account(org_id, source)
        feature_times: list[float] = []
        if transactions:
            for _ in range(30):
                builder = FeatureBuilder()
                start = time.perf_counter()
                builder.build(transactions[0])
                feature_times.append((time.perf_counter() - start) * 1000)
            OUT["feature_build"] = summarize("feature build", feature_times)

        print("\n=== 5. AI scoring latency (rules only, no serving model) ===")
        scorer = FraudScoringService(session, ai_on)
        score_no_explain: list[float] = []
        score_with_explain: list[float] = []
        if transactions:
            for transaction in transactions[:12]:
                start = time.perf_counter()
                scorer.score_transaction(
                    organization_id=org_id,
                    reader=reader,
                    transaction=transaction,
                    explain=False,
                    create_alert=False,
                )
                score_no_explain.append((time.perf_counter() - start) * 1000)
                session.rollback()  # keep the measurement side-effect free

            for transaction in transactions[:6]:
                start = time.perf_counter()
                scorer.score_transaction(
                    organization_id=org_id,
                    reader=reader,
                    transaction=transaction,
                    explain=True,
                    create_alert=False,
                )
                score_with_explain.append((time.perf_counter() - start) * 1000)
                session.rollback()
        OUT["ai_score_no_explain"] = summarize("score (no explanation)", score_no_explain)
        OUT["ai_score_with_explain"] = summarize("score (with explanation)", score_with_explain)

        print("\n=== 6. Rule evaluation latency (pure CPU) ===")
        from ledgercore.modules.intelligence.features.engineering import FEATURE_NAMES
        from ledgercore.modules.intelligence.fraud.rules import evaluate_rules

        rule_times: list[float] = []
        features = dict.fromkeys(FEATURE_NAMES, 1.0)
        for _ in range(2000):
            start = time.perf_counter()
            evaluate_rules(features)
            rule_times.append((time.perf_counter() - start) * 1000)
        OUT["rules_eval"] = summarize("rules evaluation", rule_times)

        print("\n=== 7. Memory footprint ===")
        tracemalloc.start()
        before = tracemalloc.get_traced_memory()[0]
        builder = FeatureBuilder()
        snapshots = [builder.build(t) for t in transactions[:50]]
        during = tracemalloc.get_traced_memory()[0]
        tracemalloc.stop()
        memory = {
            "rss_mb": round(process.memory_info().rss / (1024**2), 1),
            "feature_vectors_bytes": during - before,
            "vectors": len(snapshots),
        }
        print(f"  process RSS: {memory['rss_mb']} MB")
        print(f"  {len(snapshots)} feature vectors: {memory['feature_vectors_bytes']} bytes")
        OUT["memory"] = memory

        print("\n=== 8. Throughput (sequential) ===")
        start = time.perf_counter()
        count = 40
        for index in range(count):
            service_on.create_transfer(
                organization_id=org_id,
                source_account_id=source,
                destination_account_id=destination,
                amount=Decimal(f"{5 + index}.00"),
                currency="BRL",
            )
            session.commit()
        elapsed = time.perf_counter() - start
        throughput = count / elapsed
        OUT["throughput"] = {
            "transfers": count,
            "seconds": round(elapsed, 3),
            "per_second": round(throughput, 2),
        }
        print(f"  {count} transfers in {elapsed:.2f} s -> {throughput:.1f} transfers/s")

    OUT["system_under_load"] = {
        "cpu_percent": psutil.cpu_percent(interval=1.0),
        "memory_percent": psutil.virtual_memory().percent,
    }
    print(
        f"\n  CPU during measurement: {OUT['system_under_load']['cpu_percent']}%  "
        f"memory: {OUT['system_under_load']['memory_percent']}%"
    )

    report = Path("var/ai/performance.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(OUT, indent=2), encoding="utf-8")
    print(f"\n  report written to {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
