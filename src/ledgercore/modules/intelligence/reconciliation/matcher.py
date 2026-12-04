"""Intelligent reconciliation: scored candidate matching.

This is **advisory only**. It proposes pairings; a human (or the existing
deterministic reconciler) remains the authority. Rules enforced here:

* Currency incompatibility is a **hard blocker**, never a weighted penalty.
* Ambiguity is surfaced: when several internal records score close together,
  the candidate is flagged for review rather than picked arbitrarily.
* A suggestion is never auto-accepted, never mutates a journal, never deletes a
  discrepancy.
* The score is a *similarity* in ``[0, 1]``. It is **not** a calibrated
  probability and the API says so.

Scoring factors are additive with documented weights, so an operator can see
exactly why a pair was suggested.
"""

from __future__ import annotations

import difflib
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.intelligence.contracts import (
    CoreDataReader,
    PaymentProjection,
    ReconciliationItemProjection,
)
from ledgercore.modules.intelligence.models import (
    AIReconciliationCandidate,
    CandidateConfidence,
    CandidateStatus,
)
from ledgercore.shared.observability.logging import get_logger
from ledgercore.shared.observability.metrics import metrics

logger = get_logger("intelligence.reconciliation")

MATCHER_MODEL_CODE = "reconciliation.matcher"

#: Documented factor weights. They sum to 1.0 so the score is interpretable.
FACTOR_WEIGHTS: dict[str, float] = {
    "amount": 0.40,
    "time": 0.20,
    "reference": 0.20,
    "description": 0.10,
    "currency": 0.05,
    "type": 0.05,
}

MAX_TIME_DIFF_HOURS = 168.0  # a week: beyond this the time factor is zero


@dataclass(frozen=True, slots=True)
class MatchFactor:
    name: str
    weight: float
    raw_score: float
    contribution: float
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "weight": self.weight,
            "raw_score": round(self.raw_score, 4),
            "contribution": round(self.contribution, 4),
            "detail": self.detail,
        }


@dataclass(slots=True)
class MatchCandidate:
    external_reference: str | None
    internal_reference: str | None
    internal_payment_id: uuid.UUID | None
    score: float
    confidence: str
    factors: list[MatchFactor] = field(default_factory=list)
    blocking_issues: list[str] = field(default_factory=list)
    explanation: str = ""

    @property
    def is_blocked(self) -> bool:
        return bool(self.blocking_issues)

    def as_dict(self) -> dict[str, Any]:
        return {
            "external_reference": self.external_reference,
            "internal_reference": self.internal_reference,
            "internal_payment_id": str(self.internal_payment_id) if self.internal_payment_id else None,
            "score": round(self.score, 4),
            "confidence": self.confidence,
            "factors": [f.as_dict() for f in self.factors],
            "blocking_issues": self.blocking_issues,
            "explanation": self.explanation,
        }


def _amount_similarity(a: Decimal | None, b: Decimal | None) -> tuple[float, str]:
    """Symmetric similarity, tolerant of small rounding differences."""
    if a is None or b is None:
        return 0.0, "amount missing on one side"
    left, right = Decimal(a), Decimal(b)
    if left == right:
        return 1.0, "amounts are identical"
    largest = max(abs(left), abs(right), Decimal("0.01"))
    relative = abs(left - right) / largest
    score = max(0.0, 1.0 - float(relative) * 4.0)  # 25% relative gap -> 0
    return score, f"relative difference {float(relative):.4f}"


def _time_similarity(a: datetime | None, b: datetime | None) -> tuple[float, str]:
    if a is None or b is None:
        return 0.0, "timestamp missing on one side"
    hours = abs((a - b).total_seconds()) / 3600.0
    if hours <= 0.01:
        return 1.0, "timestamps coincide"
    score = max(0.0, 1.0 - hours / MAX_TIME_DIFF_HOURS)
    return score, f"{hours:.2f}h apart"


def _text_similarity(a: str | None, b: str | None) -> tuple[float, str]:
    if not a or not b:
        return 0.0, "reference missing on one side"
    ratio = difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()
    return float(ratio), f"sequence similarity {ratio:.3f}"


def score_pair(
    *,
    external_reference: str | None,
    internal_reference: str | None,
    external_amount: Decimal | None,
    internal_amount: Decimal | None,
    external_currency: str | None,
    internal_currency: str | None,
    external_occurred_at: datetime | None,
    internal_occurred_at: datetime | None,
    external_description: str | None = None,
    internal_type: str | None = None,
    external_type: str | None = None,
    thresholds: tuple[float, float, float] | None = None,
) -> MatchCandidate:
    """Score one external/internal pair with documented additive factors."""
    high, medium, minimum = thresholds or (0.85, 0.65, 0.55)
    blocking: list[str] = []

    # Currency is a hard constraint: a BRL record can never match a USD one.
    currency_matches = (
        external_currency is None
        or internal_currency is None
        or external_currency == internal_currency
    )
    if not currency_matches:
        blocking.append(
            f"currency mismatch: external {external_currency} vs internal {internal_currency}"
        )
    currency_score = 1.0 if currency_matches else 0.0

    amount_score, amount_detail = _amount_similarity(external_amount, internal_amount)
    time_score, time_detail = _time_similarity(external_occurred_at, internal_occurred_at)
    reference_score, reference_detail = _text_similarity(external_reference, internal_reference)
    description_score, description_detail = _text_similarity(external_description, internal_reference)
    type_score = (
        1.0 if not external_type or not internal_type or external_type == internal_type else 0.4
    )

    raw = {
        "amount": (amount_score, amount_detail),
        "time": (time_score, time_detail),
        "reference": (reference_score, reference_detail),
        "description": (description_score, description_detail),
        "currency": (currency_score, "currencies compatible" if currency_matches else "incompatible"),
        "type": (type_score, "type compatible" if type_score == 1.0 else "type differs"),
    }

    factors = [
        MatchFactor(
            name=name,
            weight=FACTOR_WEIGHTS[name],
            raw_score=raw[name][0],
            contribution=FACTOR_WEIGHTS[name] * raw[name][0],
            detail=raw[name][1],
        )
        for name in FACTOR_WEIGHTS
    ]
    score = round(sum(f.contribution for f in factors), 4)

    if blocking:
        score = 0.0
        confidence = CandidateConfidence.NO_MATCH.value
    elif score >= high:
        confidence = CandidateConfidence.HIGH.value
    elif score >= medium:
        confidence = CandidateConfidence.MEDIUM.value
    elif score >= minimum:
        confidence = CandidateConfidence.LOW.value
    else:
        confidence = CandidateConfidence.NO_MATCH.value

    dominant = sorted(factors, key=lambda f: f.contribution, reverse=True)[:2]
    explanation = (
        "Suggested because "
        + "; ".join(f"{f.name} contributed {f.contribution:.2f} ({f.detail})" for f in dominant)
        + f". Overall similarity {score:.3f}. This is a similarity score, not a probability."
    )
    if blocking:
        explanation = "Rejected automatically: " + "; ".join(blocking)

    return MatchCandidate(
        external_reference=external_reference,
        internal_reference=internal_reference,
        internal_payment_id=None,
        score=score,
        confidence=confidence,
        factors=factors,
        blocking_issues=blocking,
        explanation=explanation,
    )


class IntelligentReconciliationService:
    """Generates and persists candidate matches for unreconciled items."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    def suggest_for_item(
        self,
        *,
        organization_id: uuid.UUID,
        reader: CoreDataReader,
        item: ReconciliationItemProjection,
        max_candidates: int = 3,
        persist: bool = True,
    ) -> list[MatchCandidate]:
        """Score every plausible internal payment for one external record."""
        since = None
        until = None
        if item.external_occurred_at is not None:
            from datetime import timedelta

            tolerance = timedelta(hours=self.settings.ai_reconciliation_time_tolerance_hours)
            since = item.external_occurred_at - tolerance
            until = item.external_occurred_at + tolerance

        payments = reader.payments(organization_id, since=since, until=until, limit=300)
        thresholds = (
            self.settings.ai_reconciliation_high_confidence,
            self.settings.ai_reconciliation_medium_confidence,
            self.settings.ai_reconciliation_min_score,
        )

        scored: list[MatchCandidate] = []
        for payment in payments:
            candidate = self._score_against(item, payment, thresholds)
            candidate.internal_payment_id = payment.payment_id
            if not candidate.is_blocked and candidate.score >= thresholds[2]:
                scored.append(candidate)

        scored.sort(key=lambda c: c.score, reverse=True)
        # Ambiguity detection: two close top scores means a human must choose.
        if len(scored) >= 2 and (scored[0].score - scored[1].score) < 0.05:
            for candidate in scored[:2]:
                candidate.blocking_issues.append(
                    "ambiguous: another candidate scores within 0.05"
                )
                candidate.confidence = CandidateConfidence.LOW.value
                candidate.explanation += " Flagged for review due to ambiguity."

        selected = scored[:max_candidates]
        if persist and selected:
            self._persist(organization_id, item, selected)
        return selected

    def _score_against(
        self,
        item: ReconciliationItemProjection,
        payment: PaymentProjection,
        thresholds: tuple[float, float, float],
    ) -> MatchCandidate:
        return score_pair(
            external_reference=item.external_reference,
            internal_reference=payment.external_reference or payment.reference,
            external_amount=item.external_amount,
            internal_amount=payment.amount,
            external_currency=item.external_currency,
            internal_currency=payment.currency,
            external_occurred_at=item.external_occurred_at,
            internal_occurred_at=payment.created_at,
            external_description=(item.raw_external or {}).get("description")
            if item.raw_external
            else None,
            internal_type="PAYMENT",
            external_type=(item.raw_external or {}).get("type") if item.raw_external else None,
            thresholds=thresholds,
        )

    def _persist(
        self,
        organization_id: uuid.UUID,
        item: ReconciliationItemProjection,
        candidates: list[MatchCandidate],
    ) -> None:
        for candidate in candidates:
            existing = self.session.execute(
                select(AIReconciliationCandidate).where(
                    AIReconciliationCandidate.organization_id == organization_id,
                    AIReconciliationCandidate.external_reference == item.external_reference,
                    AIReconciliationCandidate.internal_payment_id == candidate.internal_payment_id,
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.score = Decimal(str(candidate.score))
                existing.confidence = candidate.confidence
                existing.factors = [f.as_dict() for f in candidate.factors]
                existing.explanation = candidate.explanation[:2000]
                existing.blocking_issues = candidate.blocking_issues or None
                continue
            self.session.add(
                AIReconciliationCandidate(
                    organization_id=organization_id,
                    run_id=item.run_id,
                    item_id=item.item_id,
                    external_reference=item.external_reference,
                    external_amount=item.external_amount,
                    external_currency=item.external_currency,
                    external_occurred_at=item.external_occurred_at,
                    internal_reference=candidate.internal_reference,
                    internal_payment_id=candidate.internal_payment_id,
                    internal_amount=item.internal_amount,
                    internal_currency=item.internal_currency,
                    internal_occurred_at=item.internal_occurred_at,
                    score=Decimal(str(candidate.score)),
                    confidence=candidate.confidence,
                    factors=[f.as_dict() for f in candidate.factors],
                    explanation=candidate.explanation[:2000],
                    blocking_issues=candidate.blocking_issues or None,
                    model_code=MATCHER_MODEL_CODE,
                    status=CandidateStatus.SUGGESTED.value,
                )
            )
            metrics.ai_reconciliation_candidates_total.labels(
                confidence=candidate.confidence
            ).inc()
        self.session.flush()

    # ---------------------------------------------------------------- review
    def review(
        self,
        *,
        organization_id: uuid.UUID,
        candidate_id: uuid.UUID,
        accepted: bool,
        note: str,
        reviewer_id: uuid.UUID | None = None,
    ) -> AIReconciliationCandidate:
        """Record a human decision. It never mutates the reconciliation itself."""
        from ledgercore.shared.database.base import utcnow
        from ledgercore.shared.exceptions import NotFoundError, ValidationError

        candidate = self.session.get(AIReconciliationCandidate, candidate_id)
        if candidate is None or candidate.organization_id != organization_id:
            raise NotFoundError(f"reconciliation candidate {candidate_id} not found")
        if candidate.confidence == CandidateConfidence.NO_MATCH.value:
            raise ValidationError(
                "a candidate with no match cannot be accepted", code="candidate_not_matchable"
            )
        if candidate.blocking_issues:
            raise ValidationError(
                "a blocked candidate cannot be accepted; resolve the blocking issues first",
                code="candidate_blocked",
                details={"issues": candidate.blocking_issues},
            )
        candidate.status = (
            CandidateStatus.ACCEPTED.value if accepted else CandidateStatus.REJECTED.value
        )
        candidate.reviewed_by = reviewer_id
        candidate.reviewed_at = utcnow()
        candidate.review_note = note[:1000]
        self.session.flush()
        return candidate

    # ----------------------------------------------------------------- reads
    def list_candidates(
        self,
        organization_id: uuid.UUID,
        *,
        status: str | None = None,
        confidence: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AIReconciliationCandidate], int]:
        from sqlalchemy import func

        conditions = [AIReconciliationCandidate.organization_id == organization_id]
        if status:
            conditions.append(AIReconciliationCandidate.status == status)
        if confidence:
            conditions.append(AIReconciliationCandidate.confidence == confidence)
        total = self.session.execute(
            select(func.count(AIReconciliationCandidate.id)).where(*conditions)
        ).scalar_one()
        rows = list(
            self.session.execute(
                select(AIReconciliationCandidate)
                .where(*conditions)
                .order_by(AIReconciliationCandidate.score.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        return rows, int(total)


__all__ = [
    "FACTOR_WEIGHTS",
    "MATCHER_MODEL_CODE",
    "AIReconciliationCandidate",
    "IntelligentReconciliationService",
    "MatchCandidate",
    "MatchFactor",
    "score_pair",
]
