"""Deterministic synthetic financial dataset generator.

**These are synthetic data. They are not real financial records.** They exist so
the intelligence layer can be trained and evaluated without touching customer
data, and so results are reproducible on any machine.

Design goals:

* **Deterministic** — a fixed ``seed`` produces byte-identical output.
* **Labelled** — every row carries ``is_fraud``, ``is_anomaly`` and
  ``scenario`` so supervised and unsupervised evaluation are both possible.
* **Leak-free splits** — splitting is done by *entity* (customer/account), not
  by row, and the temporal split respects chronology. A transaction from the
  same account never appears in both train and test.
* **Documented distributions** — see ``SCENARIO_CATALOG``.

Known limitations (documented, not hidden):

* Fraud patterns are *injected*, so a model that learns them will look better
  than it would on real adversarial traffic.
* The fraud rate is artificially high relative to real-world base rates.
* Behaviour is stationary within a scenario; there is no seasonality beyond the
  injected weekday effect.
"""

from __future__ import annotations

import hashlib
import math
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import numpy as np

from ledgercore.modules.intelligence.features.engineering import MISSING_SENTINEL
from ledgercore.shared.domain import StrEnum

CURRENCIES: tuple[str, ...] = ("BRL", "USD", "EUR")
TRANSACTION_TYPES: tuple[str, ...] = (
    "TRANSFER",
    "INTERNAL_TRANSFER",
    "DEPOSIT",
    "WITHDRAWAL",
    "PAYMENT",
)


class Scenario(StrEnum):
    """Injected behavioural scenarios."""

    NORMAL = "NORMAL"
    HIGH_VALUE = "HIGH_VALUE"
    HIGH_FREQUENCY = "HIGH_FREQUENCY"
    BEHAVIOUR_CHANGE = "BEHAVIOUR_CHANGE"
    DUPLICATE = "DUPLICATE"
    CURRENCY_MIX = "CURRENCY_MIX"
    RISK_STRUCTURING = "RISK_STRUCTURING"
    DORMANT_REACTIVATION = "DORMANT_REACTIVATION"
    ROUND_AMOUNT = "ROUND_AMOUNT"
    RECONCILIATION_DIVERGENCE = "RECONCILIATION_DIVERGENCE"


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    """Documents how a scenario is generated (and its fraud label)."""

    code: Scenario
    shares: float
    fraud_rate: float
    anomaly_rate: float
    description: str


#: The generator's documented distribution. Shares sum to 1.0.
SCENARIO_CATALOG: tuple[ScenarioSpec, ...] = (
    ScenarioSpec(
        Scenario.NORMAL, 0.58, 0.0, 0.01,
        "Baseline behaviour: lognormal amounts around the account mean, weekday effect.",
    ),
    ScenarioSpec(
        Scenario.HIGH_VALUE, 0.09, 0.35, 0.85,
        "Amounts 4-12x the account baseline, occasionally clustered.",
    ),
    ScenarioSpec(
        Scenario.HIGH_FREQUENCY, 0.08, 0.30, 0.80,
        "Bursts of 8-25 transactions within minutes.",
    ),
    ScenarioSpec(
        Scenario.BEHAVIOUR_CHANGE, 0.07, 0.20, 0.70,
        "Structural break: the account's amount distribution shifts mid-history.",
    ),
    ScenarioSpec(
        Scenario.DUPLICATE, 0.05, 0.45, 0.60,
        "Near-identical operation repeated within a short window.",
    ),
    ScenarioSpec(
        Scenario.CURRENCY_MIX, 0.04, 0.05, 0.25,
        "Operations spread over BRL/USD/EUR with FX-driven amounts.",
    ),
    ScenarioSpec(
        Scenario.RISK_STRUCTURING, 0.04, 0.60, 0.90,
        "Many amounts just under a round threshold (structuring signal).",
    ),
    ScenarioSpec(
        Scenario.DORMANT_REACTIVATION, 0.03, 0.25, 0.75,
        "Long inactivity followed by sudden activity.",
    ),
    ScenarioSpec(
        Scenario.ROUND_AMOUNT, 0.01, 0.10, 0.40,
        "Consistently round amounts (1000, 5000, 10000).",
    ),
    ScenarioSpec(
        Scenario.RECONCILIATION_DIVERGENCE, 0.01, 0.15, 0.55,
        "Amounts likely to diverge from an external settlement record.",
    ),
)

_SPEC_BY_CODE = {spec.code: spec for spec in SCENARIO_CATALOG}


@dataclass(slots=True)
class SyntheticAccount:
    account_id: uuid.UUID
    entity_id: int
    currency: str
    baseline_amount: float
    baseline_frequency: float
    opened_at: datetime


@dataclass(slots=True)
class SyntheticTransaction:
    transaction_id: uuid.UUID
    organization_id: uuid.UUID
    entity_id: int
    account_id: uuid.UUID
    counterparty_account_id: uuid.UUID
    transaction_type: str
    currency: str
    amount: float
    created_at: datetime
    hour_of_day: int
    weekday: int
    status: str
    scenario: str
    is_fraud: int
    is_anomaly: int
    #: Distance (in minutes) to the account's previous transaction; a strong
    #: velocity feature that is impossible to compute leak-free per row.
    minutes_since_previous: float
    description: str
    # Rolling, leak-free features filled by ``_enrich_with_rolling_features``.
    baseline_amount_ref: float = MISSING_SENTINEL
    amount_to_baseline_ratio: float = MISSING_SENTINEL
    zscore_amount: float = MISSING_SENTINEL
    velocity_1h: int = 0
    velocity_24h: int = 0
    transactions_last_7d: int = 0
    history_size: int = 0
    historical_failure_rate: float = MISSING_SENTINEL
    historical_anomaly_count: int = 0

    def as_row(self) -> dict[str, Any]:
        return {
            "transaction_id": str(self.transaction_id),
            "organization_id": str(self.organization_id),
            "entity_id": self.entity_id,
            "account_id": str(self.account_id),
            "counterparty_account_id": str(self.counterparty_account_id),
            "transaction_type": self.transaction_type,
            "currency": self.currency,
            "amount": f"{Decimal(str(round(self.amount, 2))):f}",
            "created_at": self.created_at.isoformat(),
            "hour_of_day": self.hour_of_day,
            "weekday": self.weekday,
            "status": self.status,
            "scenario": self.scenario,
            "is_fraud": self.is_fraud,
            "is_anomaly": self.is_anomaly,
            "minutes_since_previous": round(self.minutes_since_previous, 4),
            "description": self.description,
            "baseline_amount_ref": round(self.baseline_amount_ref, 4),
            "amount_to_baseline_ratio": round(self.amount_to_baseline_ratio, 4),
            "zscore_amount": round(self.zscore_amount, 4),
            "velocity_1h": self.velocity_1h,
            "velocity_24h": self.velocity_24h,
            "transactions_last_7d": self.transactions_last_7d,
            "history_size": self.history_size,
            "historical_failure_rate": round(self.historical_failure_rate, 4),
            "historical_anomaly_count": self.historical_anomaly_count,
        }


@dataclass(slots=True)
class GeneratedDataset:
    name: str
    version: str
    seed: int
    rows: list[dict[str, Any]]
    accounts: list[SyntheticAccount] = field(default_factory=list)
    generated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def row_count(self) -> int:
        return len(self.rows)

    def label_distribution(self) -> dict[str, int]:
        fraud = sum(int(r["is_fraud"]) for r in self.rows)
        anomaly = sum(int(r["is_anomaly"]) for r in self.rows)
        return {
            "total": self.row_count,
            "fraud": fraud,
            "anomaly": anomaly,
            "legitimate": self.row_count - fraud,
        }

    def scenario_distribution(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self.rows:
            counts[row["scenario"]] = counts.get(row["scenario"], 0) + 1
        return dict(sorted(counts.items()))

    def checksum(self) -> str:
        """Stable checksum of the generated content (reproducibility proof)."""
        digest = hashlib.sha256()
        for row in self.rows:
            digest.update(
                f"{row['transaction_id']}|{row['amount']}|{row['scenario']}|"
                f"{row['is_fraud']}|{row['is_anomaly']}".encode()
            )
        return digest.hexdigest()


def _assign_scenarios(rng: np.random.Generator, count: int) -> list[str]:
    codes = [spec.code.value for spec in SCENARIO_CATALOG]
    weights = np.array([spec.shares for spec in SCENARIO_CATALOG], dtype=float)
    weights = weights / weights.sum()
    chosen = rng.choice(len(codes), size=count, p=weights)
    return [codes[i] for i in chosen]


def _round_amount(rng: np.random.Generator, scale: float) -> float:
    picks = [100.0, 250.0, 500.0, 1000.0, 2000.0, 5000.0, 10000.0]
    value = float(rng.choice(picks))
    return value * max(1.0, round(scale / 1000.0))


def generate_dataset(
    *,
    name: str = "synthetic-transactions",
    version: str = "1.0.0",
    seed: int = 42,
    n_entities: int = 120,
    days: int = 120,
    end_at: datetime | None = None,
    organization_id: uuid.UUID | None = None,
) -> GeneratedDataset:
    """Generate a deterministic labelled dataset.

    The same ``seed`` always yields the same rows, identifiers included, because
    every identifier is derived from the seed rather than from the clock or from
    OS entropy.
    """
    if n_entities < 10:
        raise ValueError("n_entities must be at least 10 to allow entity splits")
    if days < 10:
        raise ValueError("days must be at least 10 to allow a temporal split")

    rng = np.random.default_rng(seed)
    end = end_at or datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC)
    start = end - timedelta(days=days)
    org_id = organization_id or uuid.UUID(int=int(hashlib.sha256(f"org-{seed}".encode()).hexdigest()[:31], 16))

    # ---------------------------------------------------------- accounts
    accounts: list[SyntheticAccount] = []
    for entity in range(n_entities):
        currency = CURRENCIES[int(rng.integers(0, 2))]  # BRL/USD dominate
        baseline = float(math.exp(rng.normal(math.log(320.0), 0.9)))
        frequency = float(np.clip(rng.normal(2.2, 0.8), 0.4, 6.0))
        accounts.append(
            SyntheticAccount(
                account_id=_stable_uuid(seed, "account", entity),
                entity_id=entity,
                currency=currency,
                baseline_amount=max(25.0, baseline),
                baseline_frequency=frequency,
                opened_at=start - timedelta(days=int(rng.integers(30, 900))),
            )
        )

    by_entity = {a.entity_id: a for a in accounts}
    rows: list[SyntheticTransaction] = []
    counter = 0

    # ---------------------------------------------------- per-entity history
    for entity in range(n_entities):
        account = by_entity[entity]
        n_tx = max(8, round(account.baseline_frequency * days * float(rng.uniform(0.7, 1.3))))
        scenario_codes = _assign_scenarios(rng, n_tx)
        # A behaviour-change entity shifts its mean halfway through.
        shift_entity = bool(rng.random() < 0.25)
        shift_multiplier = float(rng.uniform(2.5, 6.0))
        dormant_entity = bool(rng.random() < 0.15)

        timestamps: list[datetime] = []
        cursor = start + timedelta(
            hours=float(rng.uniform(0, 72)), minutes=float(rng.uniform(0, 60))
        )
        for index in range(n_tx):
            if dormant_entity and 0.25 < index / n_tx < 0.75:
                cursor += timedelta(days=float(rng.uniform(20, 45)))
            # Weekday bias: fewer operations on weekends.
            cursor += timedelta(minutes=float(rng.exponential(60.0 * 24 / max(account.baseline_frequency, 0.4))))
            if cursor > end:
                cursor = start + timedelta(minutes=float(rng.uniform(0, 60)))
            if cursor.weekday() >= 5 and rng.random() < 0.6:
                cursor += timedelta(days=2)
            timestamps.append(cursor)

        previous_ts: datetime | None = None
        for index, (ts, scenario_code) in enumerate(zip(timestamps, scenario_codes, strict=False)):
            spec = _SPEC_BY_CODE[Scenario(scenario_code)]
            progressive = index / max(1, n_tx)

            amount = _amount_for(
                spec.code, rng, account.baseline_amount, progressive, shift_entity, shift_multiplier
            )
            tx_type = TRANSACTION_TYPES[int(rng.integers(0, len(TRANSACTION_TYPES)))]
            if spec.code in (Scenario.HIGH_FREQUENCY,):
                tx_type = "INTERNAL_TRANSFER"
            currency = account.currency
            if spec.code in (Scenario.CURRENCY_MIX,):
                currency = CURRENCIES[int(rng.integers(0, len(CURRENCIES)))]

            # Labels must reflect the *generating process*, not a coin flip.
            # A scenario either produces its characteristic pattern or it does
            # not (a fraction of rows inside each scenario are "normal-looking"
            # to create label noise). Random per-row labels would be
            # unlearnable and would make every model look broken.
            pattern_present = rng.random() < 0.85
            is_anomaly = _anomaly_label(spec.code, amount, account.baseline_amount, pattern_present)
            is_fraud = _fraud_label(spec.code, is_anomaly, rng)
            # A reconciliation divergence is never fraud-labelled but is always
            # an anomaly, keeping the two label definitions independent.
            if spec.code is Scenario.RECONCILIATION_DIVERGENCE:
                is_anomaly = 1
                is_fraud = 0

            status = "COMPLETED"
            if rng.random() < 0.06:
                status = "FAILED"

            minutes_since_previous = (
                (ts - previous_ts).total_seconds() / 60.0 if previous_ts is not None else -1.0
            )
            counterparty = by_entity[int(rng.integers(0, n_entities))]
            while counterparty.entity_id == entity and n_entities > 1:
                counterparty = by_entity[int(rng.integers(0, n_entities))]

            rows.append(
                SyntheticTransaction(
                    transaction_id=_stable_uuid(seed, "tx", counter),
                    organization_id=org_id,
                    entity_id=entity,
                    account_id=account.account_id,
                    counterparty_account_id=counterparty.account_id,
                    transaction_type=tx_type,
                    currency=currency,
                    amount=round(amount, 2),
                    created_at=ts,
                    hour_of_day=ts.hour,
                    weekday=ts.weekday(),
                    status=status,
                    scenario=scenario_code,
                    is_fraud=is_fraud,
                    is_anomaly=is_anomaly,
                    minutes_since_previous=minutes_since_previous,
                    description=_description_for(spec.code, tx_type, index),
                )
            )
            counter += 1
            previous_ts = ts

    rows.sort(key=lambda r: r.created_at)
    _enrich_with_rolling_features(rows)
    return GeneratedDataset(
        name=name,
        version=version,
        seed=seed,
        rows=[row.as_row() for row in rows],
        accounts=accounts,
    )


def _enrich_with_rolling_features(rows: list[SyntheticTransaction]) -> None:
    """Attach leak-free rolling features, computed per account in time order.

    This mirrors ``FeatureBuilder`` exactly: each row sees only rows that came
    before it for the same account. Without this the dataset would carry labels
    whose defining signal is invisible to any model — which is precisely why an
    earlier version of this generator produced an Isolation Forest that scored
    below random.
    """
    history: dict[int, list[float]] = {}
    timestamps: dict[int, list[datetime]] = {}
    failures: dict[int, int] = {}
    totals: dict[int, int] = {}

    for row in rows:  # already sorted by created_at
        entity = row.entity_id
        prior = history.setdefault(entity, [])
        prior_ts = timestamps.setdefault(entity, [])
        total = totals.get(entity, 0)
        failed = failures.get(entity, 0)

        if prior:
            window = prior[-500:]
            baseline = sum(window) / len(window)
            if len(window) >= 2:
                mean = baseline
                variance = sum((x - mean) ** 2 for x in window) / (len(window) - 1)
                stddev = math.sqrt(variance)
            else:
                stddev = 0.0
            row.baseline_amount_ref = baseline
            row.amount_to_baseline_ratio = row.amount / baseline if baseline > 0 else MISSING_SENTINEL
            row.zscore_amount = (
                (row.amount - baseline) / stddev if stddev > 1e-9 else 0.0
            )
            row.historical_failure_rate = failed / total if total else 0.0
        else:
            row.baseline_amount_ref = MISSING_SENTINEL
            row.amount_to_baseline_ratio = MISSING_SENTINEL
            row.zscore_amount = MISSING_SENTINEL
            row.historical_failure_rate = MISSING_SENTINEL

        cutoff_1h = row.created_at.timestamp() - 3600
        cutoff_24h = row.created_at.timestamp() - 86400
        cutoff_7d = row.created_at.timestamp() - 7 * 86400
        row.velocity_1h = sum(1 for ts in prior_ts if ts.timestamp() >= cutoff_1h)
        row.velocity_24h = sum(1 for ts in prior_ts if ts.timestamp() >= cutoff_24h)
        row.transactions_last_7d = sum(1 for ts in prior_ts if ts.timestamp() >= cutoff_7d)
        row.history_size = total
        row.historical_anomaly_count = 0  # filled below in a second pass

        prior.append(row.amount)
        prior_ts.append(row.created_at)
        totals[entity] = total + 1
        failures[entity] = failed + (1 if row.status == "FAILED" else 0)

    # Second pass: cumulative anomaly count (still strictly prior rows).
    anomalies_so_far: dict[int, int] = {}
    for row in rows:
        row.historical_anomaly_count = anomalies_so_far.get(row.entity_id, 0)
        anomalies_so_far[row.entity_id] = row.historical_anomaly_count + row.is_anomaly


def _anomaly_label(
    scenario: Scenario, amount: float, baseline: float, pattern_present: bool
) -> int:
    """Label an anomaly from *observable* deviation, not at random.

    A row is anomalous when the scenario's characteristic deviation is actually
    present in its amount. This makes the label learnable from features — which
    is the whole point of an evaluation set.
    """
    if scenario is Scenario.NORMAL:
        # Genuine outliers: rare, far from the account baseline.
        return 1 if amount > baseline * 6.5 else 0
    if not pattern_present:
        return 0
    if scenario is Scenario.HIGH_VALUE:
        return 1 if amount > baseline * 4.0 else 0
    if scenario is Scenario.HIGH_FREQUENCY:
        return 1 if amount < baseline * 0.85 else 0
    if scenario is Scenario.BEHAVIOUR_CHANGE:
        return 1 if amount > baseline * 2.5 else 0
    if scenario is Scenario.DUPLICATE:
        return 1
    if scenario is Scenario.RISK_STRUCTURING:
        return 1
    if scenario is Scenario.DORMANT_REACTIVATION:
        return 1 if amount > baseline * 1.5 else 0
    if scenario is Scenario.ROUND_AMOUNT:
        return 1 if amount >= 1000.0 else 0
    if scenario is Scenario.CURRENCY_MIX:
        return 1 if amount > baseline * 2.0 else 0
    if scenario is Scenario.RECONCILIATION_DIVERGENCE:
        return 1
    return 0


def _fraud_label(scenario: Scenario, is_anomaly: int, rng: np.random.Generator) -> int:
    """Fraud is a strict, scenario-conditioned subset of anomalous behaviour.

    Keeping fraud ⊂ anomaly is realistic (all fraud is unusual, not all
    unusualness is fraud) and prevents the two labels from contradicting.
    """
    if not is_anomaly:
        return 0
    spec = _SPEC_BY_CODE[scenario]
    if scenario is Scenario.RECONCILIATION_DIVERGENCE:
        return 0
    # Fraud is probable but not certain given the pattern: real investigations
    # dismiss some alerts, and the dataset should reflect that ambiguity.
    return 1 if rng.random() < spec.fraud_rate else 0


def _amount_for(
    scenario: Scenario,
    rng: np.random.Generator,
    baseline: float,
    progressive: float,
    shift_entity: bool,
    shift_multiplier: float,
) -> float:
    if scenario is Scenario.HIGH_VALUE:
        return baseline * float(rng.uniform(4.0, 12.0))
    if scenario is Scenario.RISK_STRUCTURING:
        threshold = float(rng.choice([1000.0, 5000.0, 10000.0]))
        return max(10.0, threshold - float(rng.uniform(5.0, 120.0)))
    if scenario is Scenario.ROUND_AMOUNT:
        return _round_amount(rng, baseline)
    if scenario is Scenario.DUPLICATE:
        return baseline * float(rng.uniform(0.9, 1.1))
    if scenario is Scenario.HIGH_FREQUENCY:
        return max(5.0, baseline * float(rng.uniform(0.2, 0.8)))
    if scenario is Scenario.DORMANT_REACTIVATION:
        return baseline * float(rng.uniform(1.5, 4.0))
    base = baseline * float(math.exp(rng.normal(0.0, 0.55)))
    base = max(1.0, base)
    if shift_entity and progressive > 0.5:
        base *= shift_multiplier
    return base


def _description_for(scenario: Scenario, tx_type: str, index: int) -> str:
    if scenario is Scenario.DUPLICATE:
        return f"Recurring charge #{index} (possible duplicate)"
    if scenario is Scenario.RECONCILIATION_DIVERGENCE:
        return f"External settlement pending for {tx_type.lower()} #{index}"
    if scenario is Scenario.HIGH_FREQUENCY:
        return f"Rapid {tx_type.lower()} #{index}"
    if scenario is Scenario.RISK_STRUCTURING:
        return f"Structured {tx_type.lower()} just under threshold"
    return f"{tx_type.title()} #{index}"


def _stable_uuid(seed: int, namespace: str, index: int) -> uuid.UUID:
    """Deterministic UUID derived only from the seed and position."""
    material = hashlib.sha256(f"{seed}:{namespace}:{index}".encode()).digest()
    return uuid.UUID(bytes=material[:16], version=4)


# ------------------------------------------------------------------- splits
class SplitStrategy(StrEnum):
    ENTITY = "ENTITY"
    TEMPORAL = "TEMPORAL"


@dataclass(slots=True)
class DatasetSplit:
    train: list[dict[str, Any]]
    validation: list[dict[str, Any]]
    test: list[dict[str, Any]]

    def summary(self) -> dict[str, int]:
        return {
            "train": len(self.train),
            "validation": len(self.validation),
            "test": len(self.test),
        }

    def fraud_rates(self) -> dict[str, float]:
        def rate(rows: list[dict[str, Any]]) -> float:
            if not rows:
                return 0.0
            return round(sum(int(r["is_fraud"]) for r in rows) / len(rows), 4)

        return {
            "train": rate(self.train),
            "validation": rate(self.validation),
            "test": rate(self.test),
        }


def split_dataset(
    rows: list[dict[str, Any]],
    *,
    strategy: SplitStrategy = SplitStrategy.ENTITY,
    train_ratio: float = 0.6,
    validation_ratio: float = 0.2,
) -> DatasetSplit:
    """Split **without leakage**.

    ``ENTITY`` keeps every transaction of a given account in exactly one split,
    which prevents the model from memorising an account's behaviour and then
    being "tested" on the same account.

    ``TEMPORAL`` cuts on time: past → train, then validation, then future → test.
    This is the only honest split for forecasting.
    """
    if not rows:
        return DatasetSplit(train=[], validation=[], test=[])

    if strategy is SplitStrategy.ENTITY:
        entity_ids = sorted({int(r["entity_id"]) for r in rows})
        rng = np.random.default_rng(7)  # fixed: ratio split must be reproducible
        shuffled = list(entity_ids)
        rng.shuffle(shuffled)
        n_train = max(1, int(len(shuffled) * train_ratio))
        n_val = max(1, int(len(shuffled) * validation_ratio))
        train_entities = set(shuffled[:n_train])
        val_entities = set(shuffled[n_train : n_train + n_val])
        test_entities = set(shuffled[n_train + n_val :]) or set(shuffled[-1:])
        return DatasetSplit(
            train=[r for r in rows if int(r["entity_id"]) in train_entities],
            validation=[r for r in rows if int(r["entity_id"]) in val_entities],
            test=[r for r in rows if int(r["entity_id"]) in test_entities],
        )

    ordered = sorted(rows, key=lambda r: r["created_at"])
    n = len(ordered)
    n_train = max(1, int(n * train_ratio))
    n_val = max(1, int(n * validation_ratio))
    return DatasetSplit(
        train=ordered[:n_train],
        validation=ordered[n_train : n_train + n_val],
        test=ordered[n_train + n_val :] or ordered[-1:],
    )


def verify_no_leakage(split: DatasetSplit, strategy: SplitStrategy) -> tuple[bool, list[str]]:
    """Assert the split cannot leak: entity-disjoint, or strictly chronological."""
    problems: list[str] = []
    if strategy is SplitStrategy.ENTITY:
        train_entities = {int(r["entity_id"]) for r in split.train}
        val_entities = {int(r["entity_id"]) for r in split.validation}
        test_entities = {int(r["entity_id"]) for r in split.test}
        if train_entities & val_entities:
            problems.append(f"{len(train_entities & val_entities)} entities in train and validation")
        if train_entities & test_entities:
            problems.append(f"{len(train_entities & test_entities)} entities in train and test")
        if val_entities & test_entities:
            problems.append(f"{len(val_entities & test_entities)} entities in validation and test")
    else:
        train_max = max((r["created_at"] for r in split.train), default="")
        val_min = min((r["created_at"] for r in split.validation), default="")
        val_max = max((r["created_at"] for r in split.validation), default="")
        test_min = min((r["created_at"] for r in split.test), default="")
        if split.train and split.validation and train_max > val_min:
            problems.append("train overlaps validation in time")
        if split.validation and split.test and val_max > test_min:
            problems.append("validation overlaps test in time")
    return (not problems), problems


__all__ = [
    "CURRENCIES",
    "SCENARIO_CATALOG",
    "TRANSACTION_TYPES",
    "DatasetSplit",
    "GeneratedDataset",
    "Scenario",
    "ScenarioSpec",
    "SplitStrategy",
    "SyntheticAccount",
    "SyntheticTransaction",
    "generate_dataset",
    "split_dataset",
    "verify_no_leakage",
]
