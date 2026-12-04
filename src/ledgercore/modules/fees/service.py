"""Fee calculation and accounting.

Supported calculations:

* ``FIXED`` â€” a flat amount.
* ``PERCENTAGE`` â€” ``base * rate``, clamped by min/max.
* ``TIERED`` â€” the rate of the bracket the base amount falls into
  (``tiers: [{"up_to": "1000", "rate": "0.01"}, ..., {"up_to": null, "rate": "0.005"}]``).
* ``MIXED`` â€” fixed + percentage.

All arithmetic is Decimal; the result is quantized with the rule's rounding
policy and can never be negative.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.fees.models import (
    FeeAssessment,
    FeeCalculationType,
    FeeExemption,
    FeeRule,
    FeeRuleVersion,
)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import NotFoundError, ValidationError
from ledgercore.shared.money import Money, quantize


@dataclass(frozen=True, slots=True)
class FeeQuote:
    """The outcome of a fee evaluation, before persistence."""

    rule: FeeRule
    version: FeeRuleVersion
    fee: Money
    waived: bool
    waiver_reason: str | None
    inputs: dict[str, Any]

    @property
    def is_zero(self) -> bool:
        return self.fee.is_zero()


class FeeService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ---------------------------------------------------------------- resolve
    def find_rule(
        self,
        *,
        organization_id: uuid.UUID,
        currency: str,
        transaction_type: str | None,
        product_id: uuid.UUID | None = None,
    ) -> FeeRule | None:
        """Resolve the single applicable rule.

        Deterministic precedence, most specific first:

        1. a rule scoped to the exact ``transaction_type`` beats a generic one,
        2. a rule scoped to the account's product beats an unscoped one,
        3. then the explicit ``priority`` (lower wins),
        4. then ``code`` for a stable final tiebreak.

        Fuzzy "pick whatever comes first" resolution would make pricing depend
        on insertion order, which is unacceptable for money.
        """
        now = utcnow()
        stmt = (
            select(FeeRule)
            .where(
                FeeRule.organization_id == organization_id,
                FeeRule.currency == currency,
                FeeRule.is_active.is_(True),
                FeeRule.effective_from <= now,
            )
            .order_by(FeeRule.priority, FeeRule.code)
        )
        candidates = []
        for rule in self.session.execute(stmt).scalars():
            if rule.effective_until is not None and rule.effective_until <= now:
                continue
            if rule.transaction_type not in (None, transaction_type):
                continue
            if rule.product_id is not None and rule.product_id != product_id:
                continue
            candidates.append(rule)
        if not candidates:
            return None
        candidates.sort(
            key=lambda r: (
                0 if r.transaction_type == transaction_type else 1,
                0 if r.product_id is not None else 1,
                r.priority,
                r.code,
            )
        )
        return candidates[0]

    def current_version(self, rule: FeeRule) -> FeeRuleVersion:
        version = self.session.execute(
            select(FeeRuleVersion)
            .where(FeeRuleVersion.fee_rule_id == rule.id)
            .order_by(FeeRuleVersion.version.desc())
        ).scalars().first()
        if version is None:
            raise NotFoundError(f"fee rule {rule.code} has no version")
        return version

    def _exemption(
        self, organization_id: uuid.UUID, rule_id: uuid.UUID, account_id: uuid.UUID | None
    ) -> FeeExemption | None:
        now = utcnow()
        stmt = select(FeeExemption).where(
            FeeExemption.organization_id == organization_id,
            FeeExemption.fee_rule_id == rule_id,
            FeeExemption.is_active.is_(True),
            FeeExemption.effective_from <= now,
        )
        for exemption in self.session.execute(stmt).scalars():
            if exemption.effective_until is not None and exemption.effective_until <= now:
                continue
            if exemption.account_id is not None and exemption.account_id != account_id:
                continue
            return exemption
        return None

    # -------------------------------------------------------------- calculate
    def calculate(
        self,
        version: FeeRuleVersion,
        base: Money,
        *,
        quantity: int = 1,
    ) -> tuple[Money, dict[str, Any]]:
        """Pure calculation, no I/O. Exposed for property testing."""
        if base.is_negative():
            raise ValidationError("fee base amount cannot be negative", code="fee_base_negative")
        calc = version.calculation_type
        inputs: dict[str, Any] = {"base_amount": str(base.amount), "type": calc, "quantity": quantity}

        if calc == FeeCalculationType.FIXED.value:
            raw = Decimal(version.fixed_amount or 0) * quantity
            inputs["fixed_amount"] = str(version.fixed_amount or 0)
        elif calc == FeeCalculationType.PERCENTAGE.value:
            rate = Decimal(version.percentage_rate or 0)
            raw = base.amount * rate
            inputs["percentage_rate"] = str(rate)
        elif calc == FeeCalculationType.TIERED.value:
            rate, bracket = self._tier_rate(version, base)
            raw = base.amount * rate
            inputs.update({"rate": str(rate), "bracket": bracket})
        elif calc == FeeCalculationType.MIXED.value:
            rate = Decimal(version.percentage_rate or 0)
            fixed = Decimal(version.fixed_amount or 0)
            raw = base.amount * rate + fixed
            inputs.update({"percentage_rate": str(rate), "fixed_amount": str(fixed)})
        else:  # pragma: no cover - constrained by DB
            raise ValidationError(f"unsupported fee calculation type {calc}", code="fee_type_invalid")

        if version.minimum_fee is not None:
            raw = max(raw, Decimal(version.minimum_fee))
            inputs["minimum_fee"] = str(version.minimum_fee)
        if version.maximum_fee is not None:
            raw = min(raw, Decimal(version.maximum_fee))
            inputs["maximum_fee"] = str(version.maximum_fee)

        if raw < 0:
            raw = Decimal(0)
        fee = Money(quantize(raw, base.currency, version.rounding_policy or "HALF_UP"), base.currency)
        inputs["computed_fee"] = str(fee.amount)
        return fee, inputs

    def _tier_rate(self, version: FeeRuleVersion, base: Money) -> tuple[Decimal, str]:
        tiers: list[dict[str, Any]] = list(version.tiers or [])
        if not tiers:
            raise ValidationError("tiered fee rule requires a tier table", code="fee_tiers_missing")
        for tier in tiers:
            up_to = tier.get("up_to")
            if up_to is None or base.amount <= Decimal(str(up_to)):
                return Decimal(str(tier["rate"])), str(up_to)
        return Decimal(str(tiers[-1]["rate"])), "unbounded"

    # ---------------------------------------------------------------- quote
    def quote(
        self,
        *,
        organization_id: uuid.UUID,
        currency: str,
        amount: Money,
        transaction_type: str | None,
        account_id: uuid.UUID | None = None,
        product_id: uuid.UUID | None = None,
    ) -> FeeQuote | None:
        rule = self.find_rule(
            organization_id=organization_id,
            currency=currency,
            transaction_type=transaction_type,
            product_id=product_id,
        )
        if rule is None:
            return None
        version = self.current_version(rule)
        fee, inputs = self.calculate(version, amount)

        exemption = self._exemption(organization_id, rule.id, account_id)
        waived = exemption is not None
        waiver_reason = exemption.reason if exemption else None
        if waived:
            inputs["waived_by_exemption"] = str(exemption.id)  # type: ignore[union-attr]
            fee = Money.zero(currency)
        return FeeQuote(
            rule=rule,
            version=version,
            fee=fee,
            waived=waived,
            waiver_reason=waiver_reason,
            inputs=inputs,
        )

    # -------------------------------------------------------------- persist
    def assess(
        self,
        *,
        quote: FeeQuote,
        organization_id: uuid.UUID,
        account_id: uuid.UUID | None,
        transaction_id: uuid.UUID | None,
        base_amount: Money,
        journal_id: uuid.UUID | None = None,
    ) -> FeeAssessment:
        assessment = FeeAssessment(
            organization_id=organization_id,
            fee_rule_id=quote.rule.id,
            fee_rule_version_id=quote.version.id,
            rule_version=quote.version.version,
            account_id=account_id,
            transaction_id=transaction_id,
            journal_id=journal_id,
            base_amount=base_amount.amount,
            fee_amount=quote.fee.amount,
            currency=quote.fee.currency,
            waived=quote.waived,
            waiver_reason=quote.waiver_reason,
            calculation_inputs=quote.inputs,
            assessed_at=utcnow(),
        )
        self.session.add(assessment)
        self.session.flush()
        enqueue_event(
            self.session,
            event_type=EventType.FEE_ASSESSED,
            aggregate_type="fee_assessment",
            aggregate_id=assessment.id,
            organization_id=organization_id,
            payload={
                "fee_assessment_id": assessment.id,
                "fee_rule_id": quote.rule.id,
                "rule_code": quote.rule.code,
                "rule_version": quote.version.version,
                "fee_amount": assessment.fee_amount,
                "currency": assessment.currency,
                "transaction_id": transaction_id,
                "waived": quote.waived,
            },
            settings=self.settings,
        )
        return assessment

    # ----------------------------------------------------------------- rules
    def create_rule(
        self,
        *,
        organization_id: uuid.UUID,
        code: str,
        name: str,
        currency: str,
        calculation_type: FeeCalculationType,
        fixed_amount: Decimal | None = None,
        percentage_rate: Decimal | None = None,
        minimum_fee: Decimal | None = None,
        maximum_fee: Decimal | None = None,
        tiers: list[dict[str, Any]] | None = None,
        transaction_type: str | None = None,
        description: str | None = None,
        created_by: uuid.UUID | None = None,
    ) -> FeeRule:
        existing = self.session.execute(
            select(FeeRule).where(FeeRule.organization_id == organization_id, FeeRule.code == code)
        ).scalar_one_or_none()
        if existing is not None:
            raise ValidationError(
                f"fee rule {code} already exists", code="fee_rule_duplicate"
            )
        if calculation_type == FeeCalculationType.PERCENTAGE and percentage_rate is None:
            raise ValidationError("percentage fee requires a rate", code="fee_rate_required")
        if calculation_type == FeeCalculationType.FIXED and fixed_amount is None:
            raise ValidationError("fixed fee requires an amount", code="fee_amount_required")
        if calculation_type == FeeCalculationType.TIERED and not tiers:
            raise ValidationError("tiered fee requires a tier table", code="fee_tiers_required")

        rule = FeeRule(
            organization_id=organization_id,
            code=code,
            name=name,
            description=description,
            transaction_type=transaction_type,
            currency=currency,
            is_active=True,
            current_version=1,
            effective_from=utcnow(),
        )
        self.session.add(rule)
        self.session.flush()
        version = FeeRuleVersion(
            fee_rule_id=rule.id,
            version=1,
            calculation_type=calculation_type.value
            if isinstance(calculation_type, FeeCalculationType)
            else calculation_type,
            fixed_amount=fixed_amount,
            percentage_rate=percentage_rate,
            minimum_fee=minimum_fee,
            maximum_fee=maximum_fee,
            tiers=tiers,
            apply_to_currency=currency,
            rounding_policy="HALF_UP",
            created_at=utcnow(),
            created_by=created_by,
        )
        self.session.add(version)
        self.session.flush()
        return rule

    def add_version(
        self,
        *,
        rule_id: uuid.UUID,
        fixed_amount: Decimal | None = None,
        percentage_rate: Decimal | None = None,
        minimum_fee: Decimal | None = None,
        maximum_fee: Decimal | None = None,
        tiers: list[dict[str, Any]] | None = None,
        calculation_type: FeeCalculationType | None = None,
        created_by: uuid.UUID | None = None,
    ) -> FeeRuleVersion:
        """Publish a new immutable version; historical assessments are untouched."""
        rule = self.session.get(FeeRule, rule_id)
        if rule is None:
            raise NotFoundError(f"fee rule {rule_id} not found")
        previous = self.current_version(rule)
        version = FeeRuleVersion(
            fee_rule_id=rule.id,
            version=previous.version + 1,
            calculation_type=(calculation_type.value if calculation_type else previous.calculation_type),
            fixed_amount=fixed_amount if fixed_amount is not None else previous.fixed_amount,
            percentage_rate=(
                percentage_rate if percentage_rate is not None else previous.percentage_rate
            ),
            minimum_fee=minimum_fee if minimum_fee is not None else previous.minimum_fee,
            maximum_fee=maximum_fee if maximum_fee is not None else previous.maximum_fee,
            tiers=tiers if tiers is not None else previous.tiers,
            apply_to_currency=previous.apply_to_currency,
            rounding_policy=previous.rounding_policy,
            created_at=utcnow(),
            created_by=created_by,
        )
        self.session.add(version)
        rule.current_version = version.version
        self.session.flush()
        return version

    def list_rules(
        self, organization_id: uuid.UUID, *, active_only: bool = False
    ) -> list[FeeRule]:
        stmt = select(FeeRule).where(FeeRule.organization_id == organization_id)
        if active_only:
            stmt = stmt.where(FeeRule.is_active.is_(True))
        return list(self.session.execute(stmt.order_by(FeeRule.code)).scalars())

    def assessments(
        self,
        organization_id: uuid.UUID,
        *,
        transaction_id: uuid.UUID | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[FeeAssessment]:
        stmt = select(FeeAssessment).where(FeeAssessment.organization_id == organization_id)
        if transaction_id:
            stmt = stmt.where(FeeAssessment.transaction_id == transaction_id)
        return list(
            self.session.execute(
                stmt.order_by(FeeAssessment.assessed_at.desc()).limit(limit).offset(offset)
            ).scalars()
        )



