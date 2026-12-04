"""Behavioural intelligence: windowed operational profiles per account.

Scope discipline: this analyses **operational patterns only** — amounts, counts,
timing, currency, type distribution. It deliberately does not infer anything
about people: no demographics, no lifestyle, no personal characteristics. An
account profile describes *how an account is used*, not *who uses it*.

Reliability rule: below ``ai_behavior_min_transactions`` in a window, the profile
is marked ``is_reliable=False`` and the API says so. Reporting a "behavioural
change" from two data points is noise dressed as insight.
"""

from __future__ import annotations

import statistics
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.intelligence.contracts import CoreDataReader, TransactionProjection
from ledgercore.modules.intelligence.models import AIBehavioralProfile
from ledgercore.shared.observability.logging import get_logger

logger = get_logger("intelligence.behavior")

#: Supported windows and their lookback in hours.
WINDOW_HOURS: dict[str, float] = {"1h": 1.0, "24h": 24.0, "7d": 168.0, "30d": 720.0}

#: Deviation (relative to the 30d baseline) that counts as a "notable change".
NOTABLE_DEVIATION = 0.60


@dataclass(slots=True)
class WindowProfile:
    account_id: uuid.UUID
    window: str
    currency: str
    transaction_count: int
    total_volume: Decimal
    mean_amount: Decimal | None
    median_amount: Decimal | None
    stddev_amount: Decimal | None
    p95_amount: Decimal | None
    max_amount: Decimal | None
    velocity_per_hour: float
    indicators: dict[str, Any] = field(default_factory=dict)
    deviation_from_baseline: float | None = None
    confidence: float = 0.0
    is_reliable: bool = True
    explanation: str = ""
    window_start: datetime | None = None
    window_end: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "account_id": str(self.account_id),
            "window": self.window,
            "currency": self.currency,
            "transaction_count": self.transaction_count,
            "total_volume": f"{self.total_volume:f}",
            "mean_amount": f"{self.mean_amount:f}" if self.mean_amount is not None else None,
            "median_amount": f"{self.median_amount:f}" if self.median_amount is not None else None,
            "stddev_amount": f"{self.stddev_amount:f}" if self.stddev_amount is not None else None,
            "p95_amount": f"{self.p95_amount:f}" if self.p95_amount is not None else None,
            "max_amount": f"{self.max_amount:f}" if self.max_amount is not None else None,
            "velocity_per_hour": round(self.velocity_per_hour, 4),
            "indicators": self.indicators,
            "deviation_from_baseline": (
                round(self.deviation_from_baseline, 4)
                if self.deviation_from_baseline is not None
                else None
            ),
            "confidence": round(self.confidence, 3),
            "is_reliable": self.is_reliable,
            "explanation": self.explanation,
            "window_start": self.window_start.isoformat() if self.window_start else None,
            "window_end": self.window_end.isoformat() if self.window_end else None,
        }


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def compute_window_profile(
    *,
    account_id: uuid.UUID,
    currency: str,
    transactions: list[TransactionProjection],
    window: str,
    now: datetime | None = None,
    min_transactions: int = 10,
) -> WindowProfile:
    """Build one windowed profile from the transactions inside the window."""
    end = now or datetime.now(UTC)
    hours = WINDOW_HOURS[window]
    start = end - timedelta(hours=hours)
    rows = [t for t in transactions if start <= t.created_at <= end]

    amounts = [float(t.amount) for t in rows]
    total = Decimal(sum(amounts)) if amounts else Decimal(0)

    mean = Decimal(str(statistics.fmean(amounts))) if amounts else None
    median = Decimal(str(statistics.median(amounts))) if amounts else None
    stddev = Decimal(str(statistics.pstdev(amounts))) if len(amounts) >= 2 else None
    p95_raw = _percentile(amounts, 0.95)
    max_amount = Decimal(str(max(amounts))) if amounts else None
    velocity = len(rows) / hours if hours else 0.0

    by_type: dict[str, int] = {}
    by_currency: dict[str, int] = {}
    by_hour: dict[int, int] = {}
    for row in rows:
        by_type[row.transaction_type] = by_type.get(row.transaction_type, 0) + 1
        by_currency[row.currency] = by_currency.get(row.currency, 0) + 1
        by_hour[row.created_at.hour] = by_hour.get(row.created_at.hour, 0) + 1

    failures = sum(1 for t in rows if t.status == "FAILED")
    distinct_counterparties = len(
        {t.destination_account_id for t in rows if t.destination_account_id is not None}
    )

    indicators = {
        "by_type": dict(sorted(by_type.items())),
        "by_currency": dict(sorted(by_currency.items())),
        "active_hours": sorted(by_hour),
        "failure_count": failures,
        "failure_ratio": round(failures / len(rows), 4) if rows else 0.0,
        "distinct_counterparties": distinct_counterparties,
        "night_ratio": round(
            sum(1 for t in rows if t.created_at.hour < 6 or t.created_at.hour >= 23) / len(rows), 4
        )
        if rows
        else 0.0,
    }

    reliable = len(rows) >= min_transactions
    confidence = min(1.0, len(rows) / max(1, min_transactions)) if rows else 0.0
    explanation = (
        f"{len(rows)} transactions in the last {window}, median {median if median is not None else 'n/a'}"
        f" {currency}, velocity {velocity:.2f}/h."
        if rows
        else f"No transactions in the last {window}."
    )
    if not reliable:
        explanation += (
            f" Insufficient volume ({len(rows)} < {min_transactions}); "
            "treat these figures as indicative only."
        )

    return WindowProfile(
        account_id=account_id,
        window=window,
        currency=currency,
        transaction_count=len(rows),
        total_volume=total,
        mean_amount=mean,
        median_amount=median,
        stddev_amount=stddev,
        p95_amount=Decimal(str(p95_raw)) if p95_raw is not None else None,
        max_amount=max_amount,
        velocity_per_hour=velocity,
        indicators=indicators,
        confidence=confidence,
        is_reliable=reliable,
        explanation=explanation,
        window_start=start,
        window_end=end,
    )


def compare_windows(baseline: WindowProfile, recent: WindowProfile) -> tuple[float | None, str]:
    """Relative change in volume between two windows, with a plain explanation."""
    if baseline.total_volume == 0 or not baseline.is_reliable:
        return None, "Insufficient baseline history to compare."
    change = float(recent.total_volume - baseline.total_volume) / float(baseline.total_volume)
    direction = "increased" if change > 0 else "decreased"
    text = (
        f"Volume {direction} {abs(change):.1%} from the {baseline.window} baseline "
        f"to the {recent.window} window."
    )
    if abs(change) >= NOTABLE_DEVIATION:
        text += " This exceeds the configured notable-change threshold."
    return round(change, 4), text


class BehavioralIntelligenceService:
    """Builds, persists and serves account behaviour profiles."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    @property
    def windows(self) -> tuple[str, ...]:
        configured = tuple(
            w.strip() for w in self.settings.ai_behavior_windows.split(",") if w.strip()
        )
        return tuple(w for w in configured if w in WINDOW_HOURS) or tuple(WINDOW_HOURS)

    def profile_account(
        self,
        *,
        organization_id: uuid.UUID,
        reader: CoreDataReader,
        account_id: uuid.UUID,
        persist: bool = True,
        now: datetime | None = None,
    ) -> dict[str, WindowProfile]:
        """Compute every configured window for one account."""
        account = reader.account(organization_id, account_id)
        if account is None:
            from ledgercore.shared.exceptions import NotFoundError

            raise NotFoundError(f"account {account_id} not found")

        end = now or datetime.now(UTC)
        lookback = end - timedelta(hours=max(WINDOW_HOURS.values()))
        transactions = reader.transactions_for_account(
            organization_id, account_id, since=lookback, until=end, limit=2000
        )

        profiles: dict[str, WindowProfile] = {}
        for window in self.windows:
            profiles[window] = compute_window_profile(
                account_id=account_id,
                currency=account.currency,
                transactions=transactions,
                window=window,
                now=end,
                min_transactions=self.settings.ai_behavior_min_transactions,
            )

        # Compare each window against the longest available baseline.
        baseline_window = "30d" if "30d" in profiles else self.windows[-1]
        baseline = profiles[baseline_window]
        for window, profile in profiles.items():
            if window == baseline_window:
                continue
            deviation, text = compare_windows(baseline, profile)
            profile.deviation_from_baseline = deviation
            profile.explanation = f"{profile.explanation} {text}".strip()

        if persist:
            for profile in profiles.values():
                self._persist(organization_id, profile)
        return profiles

    def _persist(self, organization_id: uuid.UUID, profile: WindowProfile) -> None:
        existing = self.session.execute(
            select(AIBehavioralProfile).where(
                AIBehavioralProfile.organization_id == organization_id,
                AIBehavioralProfile.account_id == profile.account_id,
                AIBehavioralProfile.window_name == profile.window,
                AIBehavioralProfile.window_end == profile.window_end,
            )
        ).scalar_one_or_none()
        payload = {
            "organization_id": organization_id,
            "account_id": profile.account_id,
            "window_name": profile.window,
            "currency": profile.currency,
            "transaction_count": profile.transaction_count,
            "total_volume": profile.total_volume,
            "mean_amount": profile.mean_amount,
            "median_amount": profile.median_amount,
            "stddev_amount": profile.stddev_amount,
            "p95_amount": profile.p95_amount,
            "max_amount": profile.max_amount,
            "velocity_per_hour": (
                Decimal(str(round(profile.velocity_per_hour, 4)))
                if profile.velocity_per_hour is not None
                else None
            ),
            "indicators": profile.indicators,
            "deviation_from_baseline": (
                Decimal(str(profile.deviation_from_baseline))
                if profile.deviation_from_baseline is not None
                else None
            ),
            "confidence": Decimal(str(round(profile.confidence, 3))),
            "is_reliable": profile.is_reliable,
            "explanation": profile.explanation[:2000],
            "computed_at": profile.window_end or datetime.now(UTC),
            "window_start": profile.window_start or datetime.now(UTC),
            "window_end": profile.window_end or datetime.now(UTC),
        }
        if existing is None:
            self.session.add(AIBehavioralProfile(**payload))
        else:
            for key, value in payload.items():
                setattr(existing, key, value)
        self.session.flush()

    # ------------------------------------------------------------------ reads
    def list_profiles(
        self,
        organization_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
        window: str | None = None,
        limit: int = 100,
    ) -> list[AIBehavioralProfile]:
        conditions = [AIBehavioralProfile.organization_id == organization_id]
        if account_id:
            conditions.append(AIBehavioralProfile.account_id == account_id)
        if window:
            conditions.append(AIBehavioralProfile.window_name == window)
        return list(
            self.session.execute(
                select(AIBehavioralProfile)
                .where(*conditions)
                .order_by(AIBehavioralProfile.computed_at.desc())
                .limit(limit)
            ).scalars()
        )

    def anomalies(
        self,
        organization_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Profiles whose deviation exceeds the notable-change threshold."""
        profiles = self.list_profiles(organization_id, account_id=account_id, limit=limit * 4)
        flagged = [
            profile
            for profile in profiles
            if profile.is_reliable
            and profile.deviation_from_baseline is not None
            and abs(float(profile.deviation_from_baseline)) >= NOTABLE_DEVIATION
        ]
        flagged.sort(key=lambda p: abs(float(p.deviation_from_baseline or 0)), reverse=True)
        return [
            {
                "account_id": str(profile.account_id),
                "window": profile.window_name,
                "currency": profile.currency,
                "deviation": round(float(profile.deviation_from_baseline or 0), 4),
                "transaction_count": profile.transaction_count,
                "total_volume": f"{profile.total_volume:f}",
                "confidence": float(profile.confidence or 0),
                "explanation": profile.explanation,
                "detected_at": profile.computed_at.isoformat(),
            }
            for profile in flagged[:limit]
        ]


__all__ = [
    "NOTABLE_DEVIATION",
    "WINDOW_HOURS",
    "AIBehavioralProfile",
    "BehavioralIntelligenceService",
    "WindowProfile",
    "compare_windows",
    "compute_window_profile",
]
