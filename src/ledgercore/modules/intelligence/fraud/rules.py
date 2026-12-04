"""Deterministic fraud rules — the interpretable first layer.

Rules run **before** any model and never depend on one. They produce an
explainable, auditable signal that stands on its own: if every model is
unavailable, the system still reports rule evidence.

A rule returns a hit with a stable code, a weight, and the measurements that
triggered it. The policy layer (never a model) decides what to do with the score.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ledgercore.modules.intelligence.features.engineering import FEATURE_NAMES, MISSING_SENTINEL


@dataclass(frozen=True, slots=True)
class RuleDefinition:
    code: str
    description: str
    weight: int
    severity: str


@dataclass(slots=True)
class RuleHit:
    code: str
    description: str
    weight: int
    severity: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "description": self.description,
            "weight": self.weight,
            "severity": self.severity,
            "evidence": self.evidence,
        }


#: The rule catalogue. Weights are additive and capped by the caller.
RULE_CATALOG: tuple[RuleDefinition, ...] = (
    RuleDefinition(
        "AMOUNT_ABOVE_HISTORY",
        "Amount is far above the account's historical average",
        30,
        "HIGH",
    ),
    RuleDefinition(
        "AMOUNT_ZSCORE_HIGH",
        "Amount deviates strongly from the account's own distribution",
        25,
        "HIGH",
    ),
    RuleDefinition(
        "VELOCITY_BURST",
        "Unusually many transactions in the last hour",
        28,
        "HIGH",
    ),
    RuleDefinition(
        "VELOCITY_DAILY_HIGH",
        "High transaction count in the last 24 hours",
        18,
        "MEDIUM",
    ),
    RuleDefinition(
        "RAPID_REPEAT",
        "Two transactions within seconds of each other",
        22,
        "HIGH",
    ),
    RuleDefinition(
        "STRUCTURING_PATTERN",
        "Amount sits just below a common reporting threshold",
        32,
        "CRITICAL",
    ),
    RuleDefinition(
        "ROUND_AMOUNT_LARGE",
        "Large conspicuously round amount",
        12,
        "LOW",
    ),
    RuleDefinition(
        "OUT_OF_HOURS",
        "Operation outside normal business hours",
        8,
        "LOW",
    ),
    RuleDefinition(
        "HISTORY_OF_FAILURES",
        "Account has a high historical failure rate",
        15,
        "MEDIUM",
    ),
    RuleDefinition(
        "NEW_ACCOUNT_LARGE_MOVE",
        "Large operation on a recently opened account",
        20,
        "MEDIUM",
    ),
    RuleDefinition(
        "ANOMALY_HISTORY",
        "Account accumulated multiple anomalies recently",
        16,
        "MEDIUM",
    ),
)

CATALOG_BY_CODE: dict[str, RuleDefinition] = {rule.code: rule for rule in RULE_CATALOG}


@dataclass(frozen=True, slots=True)
class RuleThresholds:
    """Configurable thresholds. Defaults are documented and testable."""

    amount_ratio_high: float = 4.0
    zscore_high: float = 3.0
    velocity_1h_burst: int = 6
    velocity_24h_high: int = 15
    rapid_repeat_minutes: float = 0.5
    failure_rate_high: float = 0.25
    new_account_days: float = 7.0
    new_account_amount: float = 5000.0
    anomaly_history_count: int = 3
    out_of_hours_start: int = 0
    out_of_hours_end: int = 5


DEFAULT_THRESHOLDS = RuleThresholds()


def evaluate_rules(
    features: dict[str, float],
    *,
    thresholds: RuleThresholds | None = None,
) -> list[RuleHit]:
    """Evaluate every rule against one feature vector.

    Features are looked up by name; missing values are treated as "unknown" and
    never trigger a rule (a rule must not fire on absence of data).
    """
    t = thresholds or DEFAULT_THRESHOLDS

    def get(name: str, default: float = MISSING_SENTINEL) -> float:
        """Read a feature, treating ``None`` as the missing sentinel."""
        value = features.get(name, default)
        return float(default if value is None else value)

    hits: list[RuleHit] = []

    ratio = get("amount_to_baseline_ratio")
    if ratio != MISSING_SENTINEL and ratio >= t.amount_ratio_high:
        hits.append(
            _hit(
                "AMOUNT_ABOVE_HISTORY",
                {"ratio": round(ratio, 3), "threshold": t.amount_ratio_high},
            )
        )

    zscore = get("zscore_amount")
    if zscore != MISSING_SENTINEL and zscore >= t.zscore_high:
        hits.append(_hit("AMOUNT_ZSCORE_HIGH", {"zscore": round(zscore, 3)}))

    velocity_1h = get("velocity_1h", 0.0)
    if velocity_1h >= t.velocity_1h_burst:
        hits.append(
            _hit("VELOCITY_BURST", {"velocity_1h": int(velocity_1h), "threshold": t.velocity_1h_burst})
        )

    velocity_24h = get("velocity_24h", 0.0)
    if velocity_24h >= t.velocity_24h_high:
        hits.append(
            _hit(
                "VELOCITY_DAILY_HIGH",
                {"velocity_24h": int(velocity_24h), "threshold": t.velocity_24h_high},
            )
        )

    minutes = get("minutes_since_previous")
    if 0 <= minutes <= t.rapid_repeat_minutes:
        hits.append(_hit("RAPID_REPEAT", {"minutes_since_previous": round(minutes, 3)}))

    if get("is_just_below_threshold", 0.0) >= 1.0:
        hits.append(
            _hit(
                "STRUCTURING_PATTERN",
                {"amount": get("amount", 0.0), "note": "just below a reporting threshold"},
            )
        )

    if get("is_round_amount", 0.0) >= 1.0 and get("amount", 0.0) >= 1000:
        hits.append(_hit("ROUND_AMOUNT_LARGE", {"amount": get("amount", 0.0)}))

    hour = float(get("hour_of_day", 12.0) or 12.0)
    if t.out_of_hours_start <= hour <= t.out_of_hours_end and get("is_night", 0.0) >= 1.0:
        hits.append(_hit("OUT_OF_HOURS", {"hour_of_day": int(hour)}))

    failure_rate = get("historical_failure_rate")
    if failure_rate != MISSING_SENTINEL and failure_rate >= t.failure_rate_high:
        hits.append(
            _hit("HISTORY_OF_FAILURES", {"failure_rate": round(failure_rate, 3)})
        )

    age = get("account_age_days")
    if age != MISSING_SENTINEL and age <= t.new_account_days and get("amount", 0.0) >= t.new_account_amount:
        hits.append(
            _hit(
                "NEW_ACCOUNT_LARGE_MOVE",
                {"account_age_days": round(age, 2), "amount": get("amount", 0.0)},
            )
        )

    anomalies = get("historical_anomaly_count", 0.0)
    if anomalies >= t.anomaly_history_count:
        hits.append(_hit("ANOMALY_HISTORY", {"historical_anomaly_count": int(anomalies)}))

    return hits


def _hit(code: str, evidence: dict[str, Any]) -> RuleHit:
    definition = CATALOG_BY_CODE[code]
    return RuleHit(
        code=code,
        description=definition.description,
        weight=definition.weight,
        severity=definition.severity,
        evidence=evidence,
    )


def rules_score(hits: list[RuleHit], *, cap: int = 100) -> int:
    """Sum of weights, capped. Independent of any model."""
    return min(cap, sum(hit.weight for hit in hits))


def feature_names_used() -> tuple[str, ...]:
    """Diagnostic: which features the rules can consult."""
    return tuple(
        name
        for name in FEATURE_NAMES
        if name
        in {
            "amount_to_baseline_ratio",
            "zscore_amount",
            "velocity_1h",
            "velocity_24h",
            "minutes_since_previous",
            "is_just_below_threshold",
            "is_round_amount",
            "hour_of_day",
            "is_night",
            "historical_failure_rate",
            "account_age_days",
            "historical_anomaly_count",
            "amount",
        }
    )


__all__ = [
    "CATALOG_BY_CODE",
    "DEFAULT_THRESHOLDS",
    "RULE_CATALOG",
    "RuleDefinition",
    "RuleHit",
    "RuleThresholds",
    "evaluate_rules",
    "feature_names_used",
    "rules_score",
]
