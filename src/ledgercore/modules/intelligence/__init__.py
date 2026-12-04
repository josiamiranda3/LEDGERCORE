"""Financial Intelligence bounded context.

An **additive** layer that observes the financial core and produces analysis.
It never writes to core tables: it reads through explicit query interfaces and
persists only its own artefacts (predictions, explanations, alerts, forecasts,
candidate matches, conversations).

The core must remain fully functional with this package absent, disabled, or
failing. See ADR-011 (separation) and ADR-020 (fallback strategy).
"""

from __future__ import annotations

__all__ = [
    "behavior",
    "copilot",
    "data",
    "explainability",
    "features",
    "forecasting",
    "fraud",
    "mlops",
    "models",
    "reconciliation",
    "training",
]
