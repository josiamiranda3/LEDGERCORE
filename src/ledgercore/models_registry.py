"""Import every model module so SQLAlchemy registers the full metadata.

Alembic and the test bootstrap both rely on this single entry point: if a
module is missing here, its tables will silently be absent from migrations.
"""

from __future__ import annotations

# Financial domain
from ledgercore.modules.accounts import models as account_models  # noqa: F401
from ledgercore.modules.analytics import models as analytics_models  # noqa: F401
from ledgercore.modules.audit import models as audit_models  # noqa: F401
from ledgercore.modules.balances import models as balance_models  # noqa: F401
from ledgercore.modules.currencies import models as currency_models  # noqa: F401
from ledgercore.modules.fees import models as fee_models  # noqa: F401
from ledgercore.modules.idempotency import models as idempotency_models  # noqa: F401

# Identity & tenancy
from ledgercore.modules.identity import models as identity_models  # noqa: F401

# Financial intelligence (AI layer)
from ledgercore.modules.intelligence import models as intelligence_models  # noqa: F401
from ledgercore.modules.ledger import models as ledger_models  # noqa: F401
from ledgercore.modules.limits import models as limit_models  # noqa: F401
from ledgercore.modules.organizations import models as organization_models  # noqa: F401
from ledgercore.modules.payments import models as payment_models  # noqa: F401
from ledgercore.modules.reconciliation import models as reconciliation_models  # noqa: F401

# Operations
from ledgercore.modules.reservations import models as reservation_models  # noqa: F401
from ledgercore.modules.risk import models as risk_models  # noqa: F401
from ledgercore.modules.transactions import models as transaction_models  # noqa: F401
from ledgercore.shared.database.orm import Base

# Infrastructure tables
from ledgercore.shared.events import models as event_models  # noqa: F401

__all__ = ["Base", "all_tables"]


def all_tables() -> list[str]:
    """Sorted list of registered table names (used by tests and docs)."""
    return sorted(Base.metadata.tables.keys())
