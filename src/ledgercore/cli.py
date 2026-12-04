"""LEDGERCORE command-line interface.

Commands
--------
``seed``     bootstrap reference data (and optionally a demo tenant)
``simulate`` generate realistic transaction traffic for demos and load tests
``check``    verify ledger integrity and balance/ledger consistency
``version``  print the version

Every command is safe to re-run: seeding is idempotent and the integrity check
is read-only.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
import uuid
from decimal import Decimal

from ledgercore import __version__
from ledgercore.config import get_settings
from ledgercore.shared.database import (
    build_engine,
    configure_database,
    has_configured_engine,
    session_scope,
)
from ledgercore.shared.observability.logging import configure_logging, get_logger

logger = get_logger("cli")


# --------------------------------------------------------------------- seed
def cmd_seed(args: argparse.Namespace) -> int:
    from ledgercore.bootstrap import bootstrap_demo_tenant, bootstrap_reference_data

    settings = get_settings()
    with session_scope() as session:
        result = bootstrap_reference_data(session, settings)
        print(
            json.dumps(
                {
                    "currencies": result.currencies,
                    "rate_sources": result.rate_sources,
                    "exchange_rates": result.exchange_rates,
                    "providers": result.providers,
                    "risk_rules": result.risk_rules,
                    "roles": result.roles,
                },
                indent=2,
            )
        )
        if args.demo:
            demo = bootstrap_demo_tenant(session, settings=settings)
            print(json.dumps(demo, indent=2, default=str))
    return 0


# ----------------------------------------------------------------- simulate
def cmd_simulate(args: argparse.Namespace) -> int:
    """Generate traffic: deposits, transfers, payments and occasional reversals."""
    from sqlalchemy import select

    from ledgercore.modules.accounts.models import Account
    from ledgercore.modules.payments.service import PaymentService
    from ledgercore.modules.reversals.service import ReversalService
    from ledgercore.modules.transactions.service import TransactionService

    settings = get_settings()
    rng = random.Random(args.seed)

    with session_scope() as session:
        accounts = list(
            session.execute(
                select(Account).where(Account.status == "ACTIVE").limit(50)
            ).scalars()
        )
        if len(accounts) < 2:
            print("error: need at least two active accounts; run `seed --demo` first")
            return 1
        if args.organization_id:
            accounts = [
                a for a in accounts if str(a.organization_id) == args.organization_id
            ]
        if len(accounts) < 2:
            print("error: not enough active accounts for the requested organization")
            return 1

        organization_id = accounts[0].organization_id
        transactions = TransactionService(session, settings)
        payments = PaymentService(session, settings)
        reversals = ReversalService(session, settings)

        completed: list[uuid.UUID] = []
        started = time.perf_counter()
        for index in range(args.count):
            source, destination = rng.sample(accounts, 2)
            amount = Decimal(rng.choice(["5.00", "12.50", "99.90", "250.00", "1.00", "777.77"]))
            try:
                result = transactions.create_transfer(
                    organization_id=organization_id,
                    source_account_id=source.id,
                    destination_account_id=destination.id,
                    amount=amount,
                    currency=source.currency,
                    description=f"simulated #{index}",
                )
                completed.append(result.transaction.id)
            except Exception as exc:
                logger.info("simulate.transfer_rejected", reason=str(exc)[:120])
                continue

            if index % 7 == 0:
                try:
                    payments.create_payment(
                        organization_id=organization_id,
                        source_account_id=source.id,
                        amount=min(amount, Decimal("50.00")),
                        currency=source.currency,
                        provider_code="simulated_fast",
                    )
                except Exception as exc:
                    logger.info("simulate.payment_rejected", reason=str(exc)[:120])

            if index % 13 == 0 and completed:
                try:
                    reversals.reverse_transaction(
                        organization_id=organization_id,
                        transaction_id=rng.choice(completed),
                        reason="simulated reversal",
                    )
                except Exception as exc:
                    logger.info("simulate.reversal_rejected", reason=str(exc)[:120])

        elapsed = time.perf_counter() - started
        print(
            json.dumps(
                {
                    "transfers_completed": len(completed),
                    "requested": args.count,
                    "elapsed_seconds": round(elapsed, 3),
                    "transfers_per_second": round(len(completed) / elapsed, 2) if elapsed else 0,
                },
                indent=2,
            )
        )
    return 0


# -------------------------------------------------------------------- check
def cmd_check(args: argparse.Namespace) -> int:
    from sqlalchemy import select

    from ledgercore.modules.administration.service import AdministrationService
    from ledgercore.modules.organizations.models import Organization

    settings = get_settings()
    failures = 0
    with session_scope() as session:
        organizations = list(session.execute(select(Organization)).scalars())
        if not organizations:
            print("no organizations found: nothing to check")
            return 0
        service = AdministrationService(session, settings)
        for organization in organizations:
            ledger = service.ledger_integrity_report(organization.id)
            balances = service.reconciliation_of_balances(organization.id)
            status = "OK" if ledger["ok"] and balances["consistent"] else "DRIFT"
            if status != "OK":
                failures += 1
            print(
                json.dumps(
                    {
                        "organization": organization.slug,
                        "status": status,
                        "journals_unbalanced": ledger["journals_unbalanced"],
                        "journals_unbalanced_functional": ledger[
                            "journals_unbalanced_functional"
                        ],
                        "accounts_checked": balances["checked_accounts"],
                        "balance_mismatches": len(balances["mismatches"]),
                    },
                    indent=2,
                )
            )
    return 1 if failures else 0


# --------------------------------------------------------------- intelligence
def cmd_ai_train(args: argparse.Namespace) -> int:
    """Train, evaluate and register the intelligence models."""
    from ledgercore.modules.intelligence.training.orchestrator import TrainingOrchestrator

    settings = get_settings()
    if not settings.ai_enabled:
        print("error: the intelligence layer is disabled; set LEDGERCORE_AI_ENABLED=true")
        return 1
    with session_scope() as session:
        outcome = TrainingOrchestrator(session, settings).run(
            seed=args.seed,
            n_entities=args.entities,
            days=args.days,
            activate=args.activate,
        )
    print(json.dumps(outcome.as_dict(), indent=2, default=str))
    return 0


def cmd_ai_dataset(args: argparse.Namespace) -> int:
    """Generate a deterministic synthetic dataset and write it to disk."""
    from pathlib import Path

    from ledgercore.modules.intelligence.data.synthetic import generate_dataset

    settings = get_settings()
    dataset = generate_dataset(seed=args.seed, n_entities=args.entities, days=args.days)
    output = Path(args.out or settings.ai_datasets_dir)
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"{dataset.name}-{dataset.version}-seed{dataset.seed}.jsonl"
    with target.open("w", encoding="utf-8") as handle:
        for row in dataset.rows:
            handle.write(json.dumps(row) + "\n")
    print(
        json.dumps(
            {
                "path": str(target),
                "rows": dataset.row_count,
                "seed": dataset.seed,
                "checksum": dataset.checksum(),
                "labels": dataset.label_distribution(),
                "scenarios": dataset.scenario_distribution(),
                "disclaimer": "Synthetic data. Not real financial records.",
            },
            indent=2,
        )
    )
    return 0


def cmd_ai_score(args: argparse.Namespace) -> int:
    """Score a single transaction and print the advisory result."""
    import uuid as _uuid

    from ledgercore.modules.intelligence.adapters import build_reader
    from ledgercore.modules.intelligence.fraud.service import FraudScoringService

    settings = get_settings()
    if not settings.ai_enabled:
        print("error: the intelligence layer is disabled; set LEDGERCORE_AI_ENABLED=true")
        return 1
    organization_id = _uuid.UUID(args.organization_id)
    transaction_id = _uuid.UUID(args.transaction_id)
    with session_scope() as session:
        reader = build_reader(session)
        transaction = reader.transaction_by_id(organization_id, transaction_id)
        if transaction is None:
            print(f"error: transaction {transaction_id} not found in that organization")
            return 1
        outcome = FraudScoringService(session, settings).score_transaction(
            organization_id=organization_id, reader=reader, transaction=transaction
        )
    print(json.dumps(outcome.as_dict(), indent=2, default=str))
    return 0


# ------------------------------------------------------------------ version
def cmd_version(_args: argparse.Namespace) -> int:
    print(__version__)
    return 0


# --------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ledgercore", description="LEDGERCORE — financial transaction engine CLI"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="bootstrap reference data")
    seed.add_argument("--demo", action="store_true", help="also create the demo tenant")
    seed.set_defaults(func=cmd_seed)

    simulate = sub.add_parser("simulate", help="generate simulated transaction traffic")
    simulate.add_argument("--count", type=int, default=50, help="number of transfers to attempt")
    simulate.add_argument("--seed", type=int, default=42, help="deterministic RNG seed")
    simulate.add_argument("--organization-id", default=None, help="restrict to one tenant")
    simulate.set_defaults(func=cmd_simulate)

    check = sub.add_parser("check", help="verify ledger integrity")
    check.set_defaults(func=cmd_check)

    version = sub.add_parser("version", help="print the version")
    version.set_defaults(func=cmd_version)

    ai_train = sub.add_parser("ai-train", help="train and register the intelligence models")
    ai_train.add_argument("--seed", type=int, default=None)
    ai_train.add_argument("--entities", type=int, default=120)
    ai_train.add_argument("--days", type=int, default=120)
    ai_train.add_argument(
        "--activate", action="store_true", help="promote the models to serving"
    )
    ai_train.set_defaults(func=cmd_ai_train)

    ai_dataset = sub.add_parser("ai-dataset", help="generate a synthetic dataset snapshot")
    ai_dataset.add_argument("--seed", type=int, default=42)
    ai_dataset.add_argument("--entities", type=int, default=120)
    ai_dataset.add_argument("--days", type=int, default=120)
    ai_dataset.add_argument("--out", default=None)
    ai_dataset.set_defaults(func=cmd_ai_dataset)

    ai_score = sub.add_parser("ai-score", help="score one transaction by id")
    ai_score.add_argument("--transaction-id", required=True)
    ai_score.add_argument("--organization-id", required=True)
    ai_score.set_defaults(func=cmd_ai_score)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings)
    if not has_configured_engine():
        configure_database(build_engine(settings))
    try:
        return int(args.func(args))
    except KeyboardInterrupt:  # pragma: no cover
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
