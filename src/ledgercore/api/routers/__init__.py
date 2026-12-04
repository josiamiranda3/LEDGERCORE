"""HTTP routers for the v1 API."""

from __future__ import annotations

__all__ = ["routers"]


def routers() -> list:
    """Return every router in registration order."""
    from ledgercore.api.routers import (
        accounts,
        admin,
        ai,
        audit,
        auth,
        currencies,
        fees,
        ledger,
        organizations,
        payments,
        reconciliation,
        reports,
        reservations,
        risk,
        transactions,
    )

    return [
        auth.router,
        organizations.router,
        accounts.router,
        transactions.router,
        ledger.router,
        payments.router,
        reservations.router,
        currencies.router,
        fees.router,
        reconciliation.router,
        risk.router,
        reports.router,
        audit.router,
        admin.router,
        ai.router,
    ]
