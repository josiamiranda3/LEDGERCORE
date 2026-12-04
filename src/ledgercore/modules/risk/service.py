"""Deterministic risk engine.

Every decision is explainable from stored evidence: the assessment row keeps
the rules that fired, their weights and the raw measurements. The optional ML
model only ever *adds* an anomaly signal to the score; it cannot block, allow
or reverse anything on its own, and the system is fully functional without it.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import Account
from ledgercore.modules.balances.models import CustomerBalance
from ledgercore.modules.risk.models import (
    ReviewStatus,
    RiskAssessment,
    RiskDecision,
    RiskEvent,
    RiskLevel,
    RiskRule,
)
from ledgercore.modules.transactions.models import Transaction, TransactionStatus
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import NotFoundError
from ledgercore.shared.observability.metrics import metrics


@dataclass(slots=True)
class RuleHit:
    code: str
    severity: str
    weight: int
    description: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class RiskEvaluation:
    score: int
    level: str
    decision: str
    hits: list[RuleHit]
    evidence: dict[str, Any]

    @property
    def blocked(self) -> bool:
        return self.decision == RiskDecision.BLOCK.value


#: Built-in deterministic rules. Organizations can override thresholds through
#: ``RiskRule.config``; the defaults below are what ships enabled.
DEFAULT_RULES: tuple[dict[str, Any], ...] = (
    {
        "code": "VELOCITY_TX_COUNT",
        "name": "Transaction velocity",
        "rule_type": "VELOCITY",
        "severity": RiskLevel.HIGH.value,
        "weight": 35,
        "description": "Too many transactions in a short window",
        "config": {"window_minutes": 10, "max_transactions": 12},
    },
    {
        "code": "AMOUNT_ABOVE_THRESHOLD",
        "name": "Unusual amount",
        "rule_type": "AMOUNT",
        "severity": RiskLevel.MEDIUM.value,
        "weight": 25,
        "description": "Amount is well above the account's recent average",
        "config": {"multiplier": 5.0, "min_sample": 3},
    },
    {
        "code": "REPEATED_FAILURES",
        "name": "Repeated failed attempts",
        "rule_type": "FAILURE_PATTERN",
        "severity": RiskLevel.HIGH.value,
        "weight": 30,
        "description": "Several failed transactions for this account recently",
        "config": {"window_minutes": 30, "max_failures": 3},
    },
    {
        "code": "BALANCE_DRAIN",
        "name": "Balance drain",
        "rule_type": "PATTERN",
        "severity": RiskLevel.CRITICAL.value,
        "weight": 40,
        "description": "The transaction would consume nearly all available balance",
        "config": {"drain_ratio": 0.95},
    },
    {
        "code": "NEW_ACCOUNT_LARGE_MOVE",
        "name": "Large move on a new account",
        "rule_type": "PATTERN",
        "severity": RiskLevel.MEDIUM.value,
        "weight": 20,
        "description": "Large transaction on an account younger than the grace period",
        "config": {"grace_hours": 24, "amount_threshold": "5000"},
    },
    {
        "code": "ROUND_AMOUNT",
        "name": "Suspiciously round amount",
        "rule_type": "PATTERN",
        "severity": RiskLevel.LOW.value,
        "weight": 10,
        "description": "Amount is a large round number, a common structuring signal",
        "config": {"min_amount": "1000"},
    },
    {
        "code": "ACCOUNT_BLOCKED_STATUS",
        "name": "Account under restriction",
        "rule_type": "ACCOUNT_STATE",
        "severity": RiskLevel.CRITICAL.value,
        "weight": 50,
        "description": "The account is not in a normal operating state",
        "config": {},
    },
    {
        "code": "ML_ANOMALY",
        "name": "ML anomaly signal",
        "rule_type": "MODEL",
        "severity": RiskLevel.MEDIUM.value,
        "weight": 15,
        "description": "The optional anomaly model flagged this transaction",
        "config": {"enabled": False},
    },
)


class RiskService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # --------------------------------------------------------------- seeding
    def seed_default_rules(self, organization_id: uuid.UUID | None = None) -> list[RiskRule]:
        created: list[RiskRule] = []
        for spec in DEFAULT_RULES:
            existing = self.session.execute(
                select(RiskRule).where(
                    RiskRule.code == spec["code"], RiskRule.organization_id == organization_id
                )
            ).scalar_one_or_none()
            if existing is None:
                rule = RiskRule(
                    organization_id=organization_id,
                    code=spec["code"],
                    name=spec["name"],
                    description=spec["description"],
                    rule_type=spec["rule_type"],
                    severity=spec["severity"],
                    weight=spec["weight"],
                    config=spec["config"],
                    is_active=True,
                )
                self.session.add(rule)
                created.append(rule)
            else:
                created.append(existing)
        self.session.flush()
        return created

    def active_rules(self, organization_id: uuid.UUID) -> list[RiskRule]:
        stmt = (
            select(RiskRule)
            .where(
                RiskRule.is_active.is_(True),
                RiskRule.organization_id.in_((organization_id, None)),
            )
            .order_by(RiskRule.code)
        )
        return list(self.session.execute(stmt).scalars())

    # -------------------------------------------------------------- evaluate
    def evaluate(
        self,
        *,
        organization_id: uuid.UUID,
        account_id: uuid.UUID | None,
        amount: Decimal,
        currency: str,
        transaction_type: str,
        occurred_at=None,
        persist: bool = True,
        transaction_id: uuid.UUID | None = None,
        payment_id: uuid.UUID | None = None,
    ) -> tuple[RiskEvaluation, RiskAssessment | None]:
        started = time.perf_counter()
        moment = occurred_at or utcnow()
        hits: list[RuleHit] = []
        evidence: dict[str, Any] = {}

        account = self.session.get(Account, account_id) if account_id else None
        if account is not None:
            evidence["account_status"] = account.status
            evidence["account_age_hours"] = round(
                (moment - account.opened_at).total_seconds() / 3600, 2
            )

        rules = {rule.code: rule for rule in self.active_rules(organization_id)}
        thresholds = self._thresholds(rules)

        # -------------------------------------------------- velocity (count)
        window = timedelta(minutes=thresholds["velocity_window_minutes"])
        recent_count = self._recent_transaction_count(account_id, moment - window, moment)
        evidence["velocity_window_minutes"] = thresholds["velocity_window_minutes"]
        evidence["velocity_count"] = recent_count
        if recent_count >= thresholds["velocity_max_transactions"]:
            hits.append(
                RuleHit(
                    code="VELOCITY_TX_COUNT",
                    severity=RiskLevel.HIGH.value,
                    weight=thresholds["weights"]["VELOCITY_TX_COUNT"],
                    description=f"{recent_count} transactions in the last "
                    f"{thresholds['velocity_window_minutes']} minutes",
                    evidence={"count": recent_count, "window_minutes": thresholds["velocity_window_minutes"]},
                )
            )

        # ------------------------------------------------- amount vs. history
        avg_amount, sample_size = self._average_amount(account_id, moment)
        evidence["historical_average"] = str(avg_amount)
        evidence["historical_sample_size"] = sample_size
        multiplier = thresholds["amount_multiplier"]
        if sample_size >= thresholds["amount_min_sample"] and avg_amount > 0:
            ratio = Decimal(amount) / avg_amount
            evidence["amount_ratio"] = round(float(ratio), 4)
            if ratio >= Decimal(str(multiplier)):
                hits.append(
                    RuleHit(
                        code="AMOUNT_ABOVE_THRESHOLD",
                        severity=RiskLevel.MEDIUM.value,
                        weight=thresholds["weights"]["AMOUNT_ABOVE_THRESHOLD"],
                        description=f"Amount is {ratio:.1f}x the historical average",
                        evidence={"ratio": round(float(ratio), 4), "average": str(avg_amount)},
                    )
                )

        # ---------------------------------------------- repeated failures
        failure_window = timedelta(minutes=thresholds["failure_window_minutes"])
        failures = self._recent_failure_count(account_id, moment - failure_window, moment)
        evidence["recent_failures"] = failures
        if failures >= thresholds["max_failures"]:
            hits.append(
                RuleHit(
                    code="REPEATED_FAILURES",
                    severity=RiskLevel.HIGH.value,
                    weight=thresholds["weights"]["REPEATED_FAILURES"],
                    description=f"{failures} failed attempts in the last "
                    f"{thresholds['failure_window_minutes']} minutes",
                    evidence={"failures": failures},
                )
            )

        # ---------------------------------------------------- balance drain
        balance = (
            self.session.get(CustomerBalance, account_id) if account_id is not None else None
        )
        if balance is not None and balance.available_balance > 0:
            drain_ratio = Decimal(amount) / Decimal(balance.available_balance)
            evidence["drain_ratio"] = round(float(drain_ratio), 4)
            if drain_ratio >= Decimal(str(thresholds["drain_ratio"])):
                hits.append(
                    RuleHit(
                        code="BALANCE_DRAIN",
                        severity=RiskLevel.CRITICAL.value,
                        weight=thresholds["weights"]["BALANCE_DRAIN"],
                        description=f"Transaction consumes {drain_ratio:.0%} of available balance",
                        evidence={
                            "drain_ratio": round(float(drain_ratio), 4),
                            "available": str(balance.available_balance),
                        },
                    )
                )

        # ------------------------------------------ new account, large move
        account_age_hours = evidence.get("account_age_hours")
        if (
            account_age_hours is not None
            and account_age_hours < thresholds["new_account_grace_hours"]
            and Decimal(amount) >= Decimal(str(thresholds["new_account_amount_threshold"]))
        ):
            hits.append(
                RuleHit(
                    code="NEW_ACCOUNT_LARGE_MOVE",
                    severity=RiskLevel.MEDIUM.value,
                    weight=thresholds["weights"]["NEW_ACCOUNT_LARGE_MOVE"],
                    description="Large movement on a recently opened account",
                    evidence={"account_age_hours": account_age_hours, "amount": str(amount)},
                )
            )

        # ------------------------------------------------------ round amount
        # Structuring often uses conspicuously round figures. Count trailing
        # zeros in the integral part: 1000/5000/20000 flag, 1234 does not.
        if Decimal(amount) >= Decimal(str(thresholds["round_min_amount"])):
            integral = Decimal(amount)
            if integral == integral.to_integral_value():
                trailing_zeros = 0
                remaining = int(integral)
                while remaining > 0 and remaining % 10 == 0:
                    remaining //= 10
                    trailing_zeros += 1
                if trailing_zeros >= 3:
                    hits.append(
                        RuleHit(
                            code="ROUND_AMOUNT",
                            severity=RiskLevel.LOW.value,
                            weight=thresholds["weights"]["ROUND_AMOUNT"],
                            description="Large round amount",
                            evidence={"amount": str(amount), "trailing_zeros": trailing_zeros},
                        )
                    )

        # ------------------------------------------------ account state rule
        if account is not None and account.status != "ACTIVE":
            hits.append(
                RuleHit(
                    code="ACCOUNT_BLOCKED_STATUS",
                    severity=RiskLevel.CRITICAL.value,
                    weight=thresholds["weights"]["ACCOUNT_BLOCKED_STATUS"],
                    description=f"Account status is {account.status}",
                    evidence={"status": account.status},
                )
            )

        # ------------------------------------------------ optional ML signal
        if self.settings.ml_enabled:
            ml_hit, ml_payload = self._ml_signal(
                amount=amount,
                account_id=account_id,
                moment=moment,
                transaction_type=transaction_type,
                evidence=evidence,
            )
            evidence["ml"] = ml_payload
            if ml_hit is not None:
                hits.append(ml_hit)

        score = min(100, sum(hit.weight for hit in hits))
        level = self._level(score)
        decision = self._decision(level)
        evaluation = RiskEvaluation(
            score=score, level=level, decision=decision, hits=hits, evidence=evidence
        )

        assessment: RiskAssessment | None = None
        if persist:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            assessment = self._persist(
                organization_id=organization_id,
                account_id=account_id,
                transaction_id=transaction_id,
                payment_id=payment_id,
                evaluation=evaluation,
                elapsed_ms=elapsed_ms,
            )
            metrics.risk_assessments_total.labels(level=level).inc()
        return evaluation, assessment

    def _thresholds(self, rules: dict[str, RiskRule]) -> dict[str, Any]:
        def cfg(code: str, key: str, default: Any) -> Any:
            rule = rules.get(code)
            if rule and rule.config and key in rule.config:
                return rule.config[key]
            return default

        default_rule = {spec["code"]: spec for spec in DEFAULT_RULES}

        def builtin(code: str, key: str) -> Any:
            return default_rule[code]["config"].get(key) if key in default_rule[code]["config"] else None

        return {
            "velocity_window_minutes": cfg(
                "VELOCITY_TX_COUNT",
                "window_minutes",
                builtin("VELOCITY_TX_COUNT", "window_minutes")
                or self.settings.risk_velocity_window_minutes,
            ),
            "velocity_max_transactions": cfg(
                "VELOCITY_TX_COUNT",
                "max_transactions",
                builtin("VELOCITY_TX_COUNT", "max_transactions")
                or self.settings.risk_velocity_max_transactions,
            ),
            "amount_multiplier": cfg("AMOUNT_ABOVE_THRESHOLD", "multiplier", 5.0),
            "amount_min_sample": cfg("AMOUNT_ABOVE_THRESHOLD", "min_sample", 3),
            "failure_window_minutes": cfg("REPEATED_FAILURES", "window_minutes", 30),
            "max_failures": cfg("REPEATED_FAILURES", "max_failures", 3),
            "drain_ratio": cfg("BALANCE_DRAIN", "drain_ratio", 0.95),
            "new_account_grace_hours": cfg("NEW_ACCOUNT_LARGE_MOVE", "grace_hours", 24),
            "new_account_amount_threshold": cfg("NEW_ACCOUNT_LARGE_MOVE", "amount_threshold", "5000"),
            "round_min_amount": cfg("ROUND_AMOUNT", "min_amount", "1000"),
            "weights": {
                code: rules[code].weight if code in rules else next(
                    (spec["weight"] for spec in DEFAULT_RULES if spec["code"] == code), 10
                )
                for code in (
                    "VELOCITY_TX_COUNT",
                    "AMOUNT_ABOVE_THRESHOLD",
                    "REPEATED_FAILURES",
                    "BALANCE_DRAIN",
                    "NEW_ACCOUNT_LARGE_MOVE",
                    "ROUND_AMOUNT",
                    "ACCOUNT_BLOCKED_STATUS",
                    "ML_ANOMALY",
                )
            },
        }

    def _recent_transaction_count(
        self, account_id: uuid.UUID | None, start, end
    ) -> int:
        if account_id is None:
            return 0
        stmt = select(func.count(Transaction.id)).where(
            Transaction.source_account_id == account_id,
            Transaction.created_at >= start,
            Transaction.created_at <= end,
        )
        return int(self.session.execute(stmt).scalar_one() or 0)

    def _recent_failure_count(self, account_id: uuid.UUID | None, start, end) -> int:
        if account_id is None:
            return 0
        stmt = select(func.count(Transaction.id)).where(
            Transaction.source_account_id == account_id,
            Transaction.status == TransactionStatus.FAILED.value,
            Transaction.created_at >= start,
            Transaction.created_at <= end,
        )
        return int(self.session.execute(stmt).scalar_one() or 0)

    def _average_amount(self, account_id: uuid.UUID | None, moment) -> tuple[Decimal, int]:
        if account_id is None:
            return Decimal(0), 0
        stmt = select(
            func.avg(Transaction.amount),
            func.count(Transaction.id),
        ).where(
            Transaction.source_account_id == account_id,
            Transaction.status == TransactionStatus.COMPLETED.value,
            Transaction.created_at <= moment,
        )
        average, count = self.session.execute(stmt).one()
        return (Decimal(average) if average is not None else Decimal(0)), int(count or 0)

    def _level(self, score: int) -> str:
        if score >= self.settings.risk_score_critical:
            return RiskLevel.CRITICAL.value
        if score >= self.settings.risk_score_high:
            return RiskLevel.HIGH.value
        if score >= self.settings.risk_score_medium:
            return RiskLevel.MEDIUM.value
        return RiskLevel.LOW.value

    def _decision(self, level: str) -> str:
        if level == RiskLevel.CRITICAL.value and self.settings.risk_block_on_critical:
            return RiskDecision.BLOCK.value
        if level in (RiskLevel.HIGH.value, RiskLevel.CRITICAL.value):
            return RiskDecision.REVIEW.value
        return RiskDecision.ALLOW.value

    def _persist(
        self,
        *,
        organization_id: uuid.UUID,
        account_id: uuid.UUID | None,
        transaction_id: uuid.UUID | None,
        payment_id: uuid.UUID | None,
        evaluation: RiskEvaluation,
        elapsed_ms: int,
    ) -> RiskAssessment:
        now = utcnow()
        assessment = RiskAssessment(
            organization_id=organization_id,
            account_id=account_id,
            transaction_id=transaction_id,
            payment_id=payment_id,
            score=evaluation.score,
            level=evaluation.level,
            decision=evaluation.decision,
            triggered_rules=[
                {"code": hit.code, "severity": hit.severity, "weight": hit.weight} for hit in evaluation.hits
            ],
            evidence=evaluation.evidence,
            review_status=(
                ReviewStatus.PENDING.value
                if evaluation.decision == RiskDecision.REVIEW.value
                else ReviewStatus.NOT_REQUIRED.value
            ),
            evaluated_at=now,
            evaluation_ms=elapsed_ms,
        )
        self.session.add(assessment)
        self.session.flush()
        for hit in evaluation.hits:
            self.session.add(
                RiskEvent(
                    assessment_id=assessment.id,
                    organization_id=organization_id,
                    rule_id=None,
                    rule_code=hit.code,
                    severity=hit.severity,
                    weight=hit.weight,
                    description=hit.description,
                    evidence=hit.evidence,
                    occurred_at=now,
                )
            )
        self.session.flush()
        enqueue_event(
            self.session,
            event_type=EventType.RISK_ASSESSED,
            aggregate_type="risk_assessment",
            aggregate_id=assessment.id,
            organization_id=organization_id,
            payload={
                "assessment_id": assessment.id,
                "transaction_id": transaction_id,
                "score": evaluation.score,
                "level": evaluation.level,
                "decision": evaluation.decision,
                "rules": [hit.code for hit in evaluation.hits],
            },
            settings=self.settings,
        )
        if evaluation.decision == RiskDecision.BLOCK.value:
            enqueue_event(
                self.session,
                event_type=EventType.RISK_BLOCKED,
                aggregate_type="risk_assessment",
                aggregate_id=assessment.id,
                organization_id=organization_id,
                payload={"assessment_id": assessment.id, "transaction_id": transaction_id},
                settings=self.settings,
            )
        elif evaluation.decision == RiskDecision.REVIEW.value:
            enqueue_event(
                self.session,
                event_type=EventType.RISK_REVIEW_REQUIRED,
                aggregate_type="risk_assessment",
                aggregate_id=assessment.id,
                organization_id=organization_id,
                payload={"assessment_id": assessment.id, "transaction_id": transaction_id},
                settings=self.settings,
            )
        return assessment

    # ------------------------------------------------------------------- ML
    def _ml_signal(
        self,
        *,
        amount: Decimal,
        account_id: uuid.UUID | None,
        moment,
        transaction_type: str,
        evidence: dict[str, Any],
    ) -> tuple[RuleHit | None, dict[str, Any]]:
        """Optional anomaly signal; silently degrades when ML is unavailable."""
        try:
            from ledgercore.modules.risk.ml import AnomalyDetector

            detector = AnomalyDetector(self.settings.ml_model_path)
            features = {
                "amount": float(amount),
                "velocity_count": float(evidence.get("velocity_count", 0)),
                "recent_failures": float(evidence.get("recent_failures", 0)),
                "account_age_hours": float(evidence.get("account_age_hours", 0) or 0),
                "amount_ratio": float(evidence.get("amount_ratio", 1.0) or 1.0),
                "drain_ratio": float(evidence.get("drain_ratio", 0) or 0),
            }
            score, is_anomaly, explanation = detector.score(features)
            payload = {
                "model": detector.model_name,
                "version": detector.version,
                "score": score,
                "is_anomaly": is_anomaly,
                "explanation": explanation,
            }
            if not is_anomaly:
                return None, payload
            weight = 15
            for rule in self.active_rules(
                uuid.UUID(int=0)
            ):  # pragma: no cover - rules are org-scoped
                if rule.code == "ML_ANOMALY":
                    weight = rule.weight
            return (
                RuleHit(
                    code="ML_ANOMALY",
                    severity=RiskLevel.MEDIUM.value,
                    weight=weight,
                    description="The anomaly model flagged this transaction",
                    evidence={"score": score, "model": detector.model_name},
                ),
                payload,
            )
        except Exception as exc:
            return None, {"error": f"{type(exc).__name__}: {exc}"}

    # ---------------------------------------------------------------- review
    def review(
        self,
        *,
        assessment_id: uuid.UUID,
        organization_id: uuid.UUID,
        approved: bool,
        note: str,
        reviewer_id: uuid.UUID | None = None,
    ) -> RiskAssessment:
        assessment = self.session.get(RiskAssessment, assessment_id)
        if assessment is None or assessment.organization_id != organization_id:
            raise NotFoundError(f"risk assessment {assessment_id} not found")
        assessment.review_status = (
            ReviewStatus.APPROVED.value if approved else ReviewStatus.REJECTED.value
        )
        assessment.reviewed_by = reviewer_id
        assessment.reviewed_at = utcnow()
        assessment.review_note = note[:1000]
        self.session.flush()
        return assessment

    # ----------------------------------------------------------------- reads
    def get_assessment(self, assessment_id: uuid.UUID, organization_id: uuid.UUID) -> RiskAssessment:
        assessment = self.session.get(RiskAssessment, assessment_id)
        if assessment is None or assessment.organization_id != organization_id:
            raise NotFoundError(f"risk assessment {assessment_id} not found")
        return assessment

    def list_assessments(
        self,
        organization_id: uuid.UUID,
        *,
        level: str | None = None,
        decision: str | None = None,
        review_status: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[RiskAssessment], int]:
        conditions = [RiskAssessment.organization_id == organization_id]
        if level:
            conditions.append(RiskAssessment.level == level)
        if decision:
            conditions.append(RiskAssessment.decision == decision)
        if review_status:
            conditions.append(RiskAssessment.review_status == review_status)
        total = self.session.execute(
            select(func.count(RiskAssessment.id)).where(*conditions)
        ).scalar_one()
        rows = list(
            self.session.execute(
                select(RiskAssessment)
                .where(*conditions)
                .order_by(RiskAssessment.evaluated_at.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        return rows, int(total)

    def events_for(self, assessment_id: uuid.UUID) -> list[RiskEvent]:
        return list(
            self.session.execute(
                select(RiskEvent)
                .where(RiskEvent.assessment_id == assessment_id)
                .order_by(RiskEvent.occurred_at)
            ).scalars()
        )


