"""LEDGERCORE domain modules — a modular monolith.

Each module owns its models, service layer and router. Modules communicate
through explicit service calls or domain events, never by reaching into each
other's persistence layer.
"""

from __future__ import annotations

__all__ = [
    "accounts",
    "administration",
    "analytics",
    "audit",
    "balances",
    "currencies",
    "fees",
    "idempotency",
    "identity",
    "ledger",
    "limits",
    "organizations",
    "payments",
    "reconciliation",
    "reservations",
    "reversals",
    "risk",
    "transactions",
]
