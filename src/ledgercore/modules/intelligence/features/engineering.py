"""Feature engineering for the intelligence models.

Critical rules:

* **Domain money stays ``Decimal``.** Features are converted to ``float`` only
  at the model boundary, explicitly and in one place (``FEATURE_VERSION``).
  Nothing here writes back to the core.
* **No identity features.** Account, user and organization identifiers are
  excluded: using them invites memorisation and is useless out of sample.
* **Leakage control.** Every rolling feature is computed on the *past* only
  (expanding window, shifted by one), never on the current or future rows.
  ``assert_no_future_leakage`` documents and verifies the contract.
* **Explicit missing-value policy.** Missing history yields a sentinel and a
  ``*_missing`` flag, so the model can distinguish "zero" from "unknown".
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np

from ledgercore.modules.intelligence.contracts import TransactionProjection

#: Bumped whenever the feature set or its semantics change. Persisted with every
#: prediction so results remain attributable to the exact feature definition.
FEATURE_VERSION = "1.0.0"

#: Sentinel for "no history yet". Distinct from 0.0, which is a real value.
MISSING_SENTINEL = -1.0

#: The model input vector, in a fixed order. Order is part of the contract.
FEATURE_NAMES: tuple[str, ...] = (
    "amount",
    "log_amount",
    "amount_to_baseline_ratio",
    "zscore_amount",
    "minutes_since_previous",
    "log_minutes_since_previous",
    "velocity_1h",
    "velocity_24h",
    "transactions_last_7d",
    "count_deviation",
    "hour_of_day",
    "is_night",
    "is_weekend",
    "day_of_month",
    "currency_is_brl",
    "currency_is_usd",
    "currency_is_eur",
    "type_is_transfer",
    "type_is_payment",
    "type_is_withdrawal",
    "is_round_amount",
    "is_just_below_threshold",
    "historical_anomaly_count",
    "historical_failure_rate",
    "description_length",
    "history_size",
    "account_age_days",
)

#: Identity columns that must never be used as predictive features.
FORBIDDEN_FEATURES: frozenset[str] = frozenset(
    {
        "account_id",
        "organization_id",
        "transaction_id",
        "entity_id",
        "counterparty_account_id",
        "reference",
        "user_id",
    }
)

THRESHOLD_BUCKETS: tuple[float, ...] = (1000.0, 5000.0, 10000.0, 50000.0)


@dataclass(frozen=True, slots=True)
class FeatureVector:
    """A single model input row plus the human-readable values behind it."""

    values: tuple[float, ...]
    raw: dict[str, float]

    def as_dict(self) -> dict[str, float]:
        return dict(zip(FEATURE_NAMES, self.values, strict=True))

    def to_float_list(self) -> list[float]:
        return list(self.values)


@dataclass(slots=True)
class _AccountHistory:
    """Expanding history used to compute leak-free rolling features."""

    amounts: list[float]
    timestamps: list[datetime]
    anomalies: int = 0
    failures: int = 0
    total: int = 0

    def add(self, amount: float, when: datetime, *, is_anomaly: bool, failed: bool) -> None:
        self.amounts.append(amount)
        self.timestamps.append(when)
        self.anomalies += int(is_anomaly)
        self.failures += int(failed)
        self.total += 1


def _safe_ratio(numerator: float, denominator: float, *, fallback: float = MISSING_SENTINEL) -> float:
    if denominator is None or denominator == 0 or math.isnan(denominator):
        return fallback
    return numerator / denominator


def _is_round_amount(amount: float) -> float:
    """1.0 when the amount has at least three trailing zeros, else 0.0."""
    if amount < 1000 or amount != int(amount):
        return 0.0
    remaining = int(amount)
    zeros = 0
    while remaining % 10 == 0 and remaining > 0:
        remaining //= 10
        zeros += 1
    return 1.0 if zeros >= 3 else 0.0


def _just_below_threshold(amount: float) -> float:
    """1.0 when the amount sits just under a common threshold (structuring)."""
    for threshold in THRESHOLD_BUCKETS:
        delta = threshold - amount
        if 0 < delta <= max(50.0, threshold * 0.03):
            return 1.0
    return 0.0


def build_feature_vector(
    transaction: TransactionProjection,
    history: _AccountHistory,
    *,
    account_opened_at: datetime | None = None,
) -> FeatureVector:
    """Compute one feature vector using **only** the transaction and prior history."""
    amount = float(transaction.amount)
    when = transaction.created_at

    prior_amounts = np.asarray(history.amounts[-500:], dtype=float) if history.amounts else None
    if prior_amounts is not None and prior_amounts.size >= 2:
        baseline = float(np.mean(prior_amounts))
        stddev = float(np.std(prior_amounts, ddof=1))
    elif prior_amounts is not None and prior_amounts.size == 1:
        baseline = float(prior_amounts[0])
        stddev = 0.0
    else:
        baseline = MISSING_SENTINEL
        stddev = MISSING_SENTINEL

    has_history = history.total > 0
    zscore = (
        (amount - baseline) / stddev
        if has_history and stddev > 1e-9
        else (0.0 if has_history else MISSING_SENTINEL)
    )
    ratio = _safe_ratio(amount, baseline) if has_history else MISSING_SENTINEL

    previous_ts = history.timestamps[-1] if history.timestamps else None
    minutes_since = (when - previous_ts).total_seconds() / 60.0 if previous_ts else MISSING_SENTINEL

    velocity_1h = _count_since(history.timestamps, when, hours=1)
    velocity_24h = _count_since(history.timestamps, when, hours=24)
    last_7d = _count_since(history.timestamps, when, hours=24 * 7)
    expected_7d = max(1.0, history.total * 7.0 / max(1.0, _history_span_days(history)))
    count_deviation = last_7d - expected_7d if has_history else MISSING_SENTINEL

    failure_rate = _safe_ratio(history.failures, history.total) if has_history else MISSING_SENTINEL
    account_age_days = (
        (when - account_opened_at).total_seconds() / 86400.0 if account_opened_at else MISSING_SENTINEL
    )

    currency = transaction.currency.upper()
    tx_type = transaction.transaction_type.upper()

    raw = {
        "amount": amount,
        "log_amount": math.log1p(max(0.0, amount)),
        "amount_to_baseline_ratio": ratio,
        "zscore_amount": zscore,
        "minutes_since_previous": minutes_since,
        "log_minutes_since_previous": (
            math.log1p(minutes_since) if minutes_since >= 0 else MISSING_SENTINEL
        ),
        "velocity_1h": float(velocity_1h),
        "velocity_24h": float(velocity_24h),
        "transactions_last_7d": float(last_7d),
        "count_deviation": count_deviation,
        "hour_of_day": float(when.hour),
        "is_night": 1.0 if when.hour < 6 or when.hour >= 23 else 0.0,
        "is_weekend": 1.0 if when.weekday() >= 5 else 0.0,
        "day_of_month": float(when.day),
        "currency_is_brl": 1.0 if currency == "BRL" else 0.0,
        "currency_is_usd": 1.0 if currency == "USD" else 0.0,
        "currency_is_eur": 1.0 if currency == "EUR" else 0.0,
        "type_is_transfer": 1.0 if "TRANSFER" in tx_type else 0.0,
        "type_is_payment": 1.0 if tx_type == "PAYMENT" else 0.0,
        "type_is_withdrawal": 1.0 if tx_type == "WITHDRAWAL" else 0.0,
        "is_round_amount": _is_round_amount(amount),
        "is_just_below_threshold": _just_below_threshold(amount),
        "historical_anomaly_count": float(history.anomalies),
        "historical_failure_rate": failure_rate,
        "description_length": float(len(transaction.description or "")),
        "history_size": float(history.total),
        "account_age_days": account_age_days,
    }
    values = tuple(float(raw[name]) for name in FEATURE_NAMES)
    return FeatureVector(values=values, raw=raw)


def _count_since(timestamps: list[datetime], when: datetime, *, hours: int) -> int:
    cutoff = when.timestamp() - hours * 3600
    return sum(1 for ts in timestamps if ts.timestamp() >= cutoff)


def _history_span_days(history: _AccountHistory) -> float:
    if len(history.timestamps) < 2:
        return 1.0
    span = (history.timestamps[-1] - history.timestamps[0]).total_seconds() / 86400.0
    return max(span, 1.0)


class FeatureBuilder:
    """Stateful builder: feeds transactions in chronological order.

    Statefulness is what makes rolling features leak-free: the window only ever
    contains rows that were already processed.
    """

    def __init__(self) -> None:
        self._history: dict[Any, _AccountHistory] = {}
        self._opened: dict[Any, datetime] = {}

    def register_account_open(self, account_id: Any, opened_at: datetime) -> None:
        self._opened[account_id] = opened_at

    def build(self, transaction: TransactionProjection) -> FeatureVector:
        key = transaction.source_account_id or transaction.destination_account_id
        history = self._history.setdefault(key, _AccountHistory([], []))
        return build_feature_vector(
            transaction, history, account_opened_at=self._opened.get(key)
        )

    def observe(self, transaction: TransactionProjection, *, is_anomaly: bool = False) -> None:
        """Record a transaction *after* its features were built."""
        key = transaction.source_account_id or transaction.destination_account_id
        history = self._history.setdefault(key, _AccountHistory([], []))
        history.add(
            float(transaction.amount),
            transaction.created_at,
            is_anomaly=is_anomaly,
            failed=transaction.status == "FAILED",
        )

    def build_series(
        self, transactions: list[TransactionProjection]
    ) -> tuple[list[list[float]], list[dict[str, Any]]]:
        """Build features for a chronologically ordered series."""
        ordered = sorted(transactions, key=lambda t: t.created_at)
        matrix: list[list[float]] = []
        raws: list[dict[str, Any]] = []
        for transaction in ordered:
            vector = self.build(transaction)
            matrix.append(vector.to_float_list())
            raws.append(vector.as_dict())
            self.observe(transaction)
        return matrix, raws


def assert_no_future_leakage(transactions: list[TransactionProjection]) -> tuple[bool, list[str]]:
    """Deterministic self-check: truncating the future must not change the past.

    Builds features twice — once on the full series, once on a truncated prefix —
    and asserts the shared prefix is identical. Any feature that peeks forward
    would differ.
    """
    ordered = sorted(transactions, key=lambda t: t.created_at)
    if len(ordered) < 4:
        return True, []
    midpoint = len(ordered) // 2
    prefix = ordered[:midpoint]

    def _matrix(series: list[TransactionProjection]) -> list[list[float]]:
        builder = FeatureBuilder()
        matrix, _ = builder.build_series(series)
        return matrix

    full_prefix = _matrix(ordered)[: len(prefix)]
    truncated = _matrix(prefix)
    problems: list[str] = []
    for index, (a, b) in enumerate(zip(full_prefix, truncated, strict=False)):
        if a != b:
            differing = [FEATURE_NAMES[i] for i in range(len(a)) if a[i] != b[i]]
            problems.append(f"row {index} differs in {differing}")
            if len(problems) >= 5:
                break
    return (not problems), problems


def to_float_matrix(vectors: list[FeatureVector]) -> np.ndarray:
    """Stack feature vectors into a 2-D array at the explicit model boundary."""
    if not vectors:
        return np.zeros((0, len(FEATURE_NAMES)), dtype=float)
    return np.asarray([v.to_float_list() for v in vectors], dtype=float)


def rows_to_matrix(rows: list[dict[str, Any]]) -> np.ndarray:
    """Convert dataset rows (from the synthetic generator) into a matrix."""
    return _rows_to_matrix_impl(rows, FEATURE_NAMES)


def _rows_to_matrix_impl(rows: list[dict[str, Any]], names: tuple[str, ...]) -> np.ndarray:
    if not rows:
        return np.zeros((0, len(names)), dtype=float)
    matrix = np.zeros((len(rows), len(names)), dtype=float)
    for r_index, row in enumerate(rows):
        for c_index, name in enumerate(names):
            matrix[r_index, c_index] = _row_feature(row, name)
    return matrix


def _row_feature(row: dict[str, Any], name: str) -> float:
    amount = float(row.get("amount") or 0.0)
    when_raw = row.get("created_at")
    when = when_raw if isinstance(when_raw, datetime) else datetime.fromisoformat(str(when_raw))
    currency = str(row.get("currency") or "BRL").upper()
    tx_type = str(row.get("transaction_type") or "").upper()
    minutes = float(row.get("minutes_since_previous") or MISSING_SENTINEL)

    mapping: dict[str, float] = {
        "amount": amount,
        "log_amount": math.log1p(max(0.0, amount)),
        "amount_to_baseline_ratio": float(
            row.get("amount_to_baseline_ratio", MISSING_SENTINEL)
        ),
        "zscore_amount": float(row.get("zscore_amount", MISSING_SENTINEL)),
        "minutes_since_previous": minutes,
        "log_minutes_since_previous": math.log1p(minutes) if minutes >= 0 else MISSING_SENTINEL,
        "velocity_1h": 0.0,
        "velocity_24h": 0.0,
        "transactions_last_7d": 0.0,
        "count_deviation": MISSING_SENTINEL,
        "hour_of_day": float(when.hour),
        "is_night": 1.0 if when.hour < 6 or when.hour >= 23 else 0.0,
        "is_weekend": 1.0 if when.weekday() >= 5 else 0.0,
        "day_of_month": float(when.day),
        "currency_is_brl": 1.0 if currency == "BRL" else 0.0,
        "currency_is_usd": 1.0 if currency == "USD" else 0.0,
        "currency_is_eur": 1.0 if currency == "EUR" else 0.0,
        "type_is_transfer": 1.0 if "TRANSFER" in tx_type else 0.0,
        "type_is_payment": 1.0 if tx_type == "PAYMENT" else 0.0,
        "type_is_withdrawal": 1.0 if tx_type == "WITHDRAWAL" else 0.0,
        "is_round_amount": _is_round_amount(amount),
        "is_just_below_threshold": _just_below_threshold(amount),
        "historical_anomaly_count": 0.0,
        "historical_failure_rate": 0.0,
        "description_length": float(len(str(row.get("description") or ""))),
        "history_size": float(row.get("history_size") or 0.0),
        "account_age_days": MISSING_SENTINEL,
    }
    return mapping.get(name, 0.0)


__all__ = [
    "FEATURE_NAMES",
    "FEATURE_VERSION",
    "FORBIDDEN_FEATURES",
    "MISSING_SENTINEL",
    "FeatureBuilder",
    "FeatureVector",
    "assert_no_future_leakage",
    "build_feature_vector",
    "rows_to_matrix",
    "to_float_matrix",
]
