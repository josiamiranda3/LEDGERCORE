"""Reconciliation engine.

Matching strategy (documented in ``docs/domain/RECONCILIATION.md``):

1. **Primary key** — external identifier (``external_reference`` /
   provider payment id). Exact match wins with confidence ``1.000``.
2. **Secondary keys** — amount + currency + time window. A candidate is only
   accepted when *exactly one* internal record fits the window; anything with
   two or more candidates becomes ``UNDER_REVIEW`` instead of being matched
   arbitrarily. Ambiguity is never resolved automatically.
3. **Duplicates** — a second external record pointing at an already-consumed
   internal record is classified ``DUPLICATE``.
4. **Residuals** — external without internal is ``MISSING_INTERNAL``; internal
   without external is ``MISSING_EXTERNAL``; matched pairs whose amounts or
   currencies differ are ``MISMATCHED``.
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.payments.models import PaymentOrder, PaymentStatus
from ledgercore.modules.reconciliation.models import (
    ReconciliationExceptionLog,
    ReconciliationItem,
    ReconciliationItemStatus,
    ReconciliationRun,
    ReconciliationRunStatus,
    ReconciliationSource,
    ReconciliationStrategy,
)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import NotFoundError, ReconciliationError, ValidationError
from ledgercore.shared.money import currency_exponent, normalize_currency, quantize
from ledgercore.shared.observability.metrics import metrics

REQUIRED_COLUMNS = ("external_reference", "amount", "currency", "occurred_at")


@dataclass(slots=True)
class ExternalRecord:
    """Normalized external record."""

    external_reference: str
    amount: Decimal
    currency: str
    occurred_at: datetime
    status: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class MatchingOutcome:
    matched: int = 0
    mismatched: int = 0
    missing_internal: int = 0
    missing_external: int = 0
    duplicate: int = 0
    review: int = 0


class ReconciliationService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ------------------------------------------------------------- ingestion
    def parse_csv(self, content: str, *, delimiter: str = ",") -> list[ExternalRecord]:
        reader = csv.DictReader(io.StringIO(content), delimiter=delimiter)
        if reader.fieldnames is None:
            raise ValidationError("CSV has no header row", code="csv_missing_header")
        missing = [c for c in REQUIRED_COLUMNS if c not in reader.fieldnames]
        if missing:
            raise ValidationError(
                f"CSV is missing required columns: {', '.join(missing)}",
                code="csv_missing_columns",
                details={"missing": missing, "found": reader.fieldnames},
            )
        records: list[ExternalRecord] = []
        errors: list[str] = []
        for line_no, row in enumerate(reader, start=2):
            try:
                records.append(self._normalize(row, source="csv", line_no=line_no))
            except ValidationError as exc:
                errors.append(f"line {line_no}: {exc.message}")
        if errors and not records:
            # Surface the first concrete problem: "no valid records" alone is
            # useless to an operator trying to fix their file.
            raise ValidationError(
                f"no valid records could be parsed from the CSV: {errors[0]}",
                code="csv_no_valid_records",
                details={"errors": errors[:20]},
            )
        return records

    def parse_json(self, content: str) -> list[ExternalRecord]:
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"invalid JSON payload: {exc}", code="json_invalid") from exc
        if isinstance(payload, dict):
            payload = payload.get("records") or payload.get("items") or payload.get("data")
            if payload is None:
                raise ValidationError(
                    "JSON object must contain a records/items/data array", code="json_missing_records"
                )
        if not isinstance(payload, list):
            raise ValidationError("JSON payload must be an array of records", code="json_not_array")
        records: list[ExternalRecord] = []
        for index, entry in enumerate(payload):
            if not isinstance(entry, dict):
                raise ValidationError(
                    f"record {index} is not an object", code="json_record_not_object"
                )
            records.append(self._normalize(entry, source="json", line_no=index))
        return records

    def _normalize(self, row: dict[str, Any], *, source: str, line_no: int) -> ExternalRecord:
        raw = {str(k): v for k, v in row.items() if k is not None}

        def pick(*names: str) -> Any:
            for name in names:
                if name in raw and raw[name] not in (None, ""):
                    return raw[name]
            return None

        reference = pick("external_reference", "reference", "payment_reference", "id")
        if not reference:
            raise ValidationError(
                f"{source} record {line_no} has no external reference",
                code="record_missing_reference",
            )
        amount_raw = pick("amount", "value", "gross_amount")
        if amount_raw is None:
            raise ValidationError(
                f"{source} record {line_no} has no amount", code="record_missing_amount"
            )
        currency_raw = pick("currency", "currency_code")
        if not currency_raw:
            raise ValidationError(
                f"{source} record {line_no} has no currency", code="record_missing_currency"
            )
        occurred_raw = pick("occurred_at", "created_at", "settled_at", "timestamp", "date")
        if not occurred_raw:
            raise ValidationError(
                f"{source} record {line_no} has no timestamp", code="record_missing_timestamp"
            )

        try:
            amount = Decimal(str(amount_raw))
        except (InvalidOperation, ValueError) as exc:
            raise ValidationError(
                f"{source} record {line_no} has an invalid amount: {amount_raw!r}",
                code="record_invalid_amount",
            ) from exc
        if amount < 0:
            raise ValidationError(
                f"{source} record {line_no} has a negative amount", code="record_negative_amount"
            )
        try:
            currency = normalize_currency(str(currency_raw))
        except Exception as exc:
            raise ValidationError(
                f"{source} record {line_no} has an invalid currency: {currency_raw!r}",
                code="record_invalid_currency",
            ) from exc
        if amount != quantize(amount, currency):
            raise ValidationError(
                f"{source} record {line_no} amount {amount} exceeds {currency} precision "
                f"({currency_exponent(currency)} decimals)",
                code="record_amount_imprecise",
            )
        try:
            occurred_at = datetime.fromisoformat(str(occurred_raw).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValidationError(
                f"{source} record {line_no} has an invalid timestamp: {occurred_raw!r}",
                code="record_invalid_timestamp",
            ) from exc
        if occurred_at.tzinfo is None:
            raise ValidationError(
                f"{source} record {line_no} timestamp must include a timezone",
                code="record_naive_timestamp",
            )
        return ExternalRecord(
            external_reference=str(reference),
            amount=amount,
            currency=currency,
            occurred_at=occurred_at,
            status=pick("status"),
            raw=raw,
        )

    # ------------------------------------------------------------------ runs
    def create_run(
        self,
        *,
        organization_id: uuid.UUID,
        source_type: ReconciliationSource | str,
        period_start: datetime,
        period_end: datetime,
        provider_code: str | None = None,
        strategy: ReconciliationStrategy | str = ReconciliationStrategy.EXTERNAL_ID_THEN_AMOUNT,
        time_tolerance_seconds: int = 300,
        amount_tolerance: Decimal = Decimal(0),
        source_name: str | None = None,
        triggered_by: uuid.UUID | None = None,
    ) -> ReconciliationRun:
        if period_end < period_start:
            raise ValidationError("period_end must not precede period_start", code="invalid_period")
        run = ReconciliationRun(
            organization_id=organization_id,
            reference=f"REC-{uuid.uuid4().hex[:20].upper()}",
            source_type=source_type.value if isinstance(source_type, ReconciliationSource) else source_type,
            source_name=source_name,
            provider_code=provider_code,
            strategy=strategy.value if isinstance(strategy, ReconciliationStrategy) else strategy,
            status=ReconciliationRunStatus.PENDING.value,
            period_start=period_start,
            period_end=period_end,
            time_tolerance_seconds=time_tolerance_seconds,
            amount_tolerance=amount_tolerance,
            triggered_by=triggered_by,
        )
        self.session.add(run)
        self.session.flush()
        return run

    def _internal_records(
        self,
        organization_id: uuid.UUID,
        period_start: datetime,
        period_end: datetime,
        provider_code: str | None,
    ) -> list[PaymentOrder]:
        stmt = select(PaymentOrder).where(
            PaymentOrder.organization_id == organization_id,
            PaymentOrder.created_at >= period_start - timedelta(seconds=3600),
            PaymentOrder.created_at <= period_end + timedelta(seconds=3600),
            PaymentOrder.status.in_(
                (
                    PaymentStatus.SETTLED.value,
                    PaymentStatus.CAPTURED.value,
                    PaymentStatus.PARTIALLY_REFUNDED.value,
                    PaymentStatus.REFUNDED.value,
                )
            ),
        )
        if provider_code:
            stmt = stmt.where(PaymentOrder.provider_code == provider_code)
        return list(self.session.execute(stmt).scalars())

    def execute(
        self,
        *,
        run: ReconciliationRun,
        external_records: list[ExternalRecord],
    ) -> ReconciliationRun:
        """Match external records against internal payments."""
        run.status = ReconciliationRunStatus.RUNNING.value
        run.started_at = utcnow()
        self.session.flush()

        try:
            outcome = self._match(run, external_records)
        except Exception as exc:
            run.status = ReconciliationRunStatus.FAILED.value
            run.error_message = f"{type(exc).__name__}: {exc}"[:1000]
            run.completed_at = utcnow()
            self.session.flush()
            enqueue_event(
                self.session,
                event_type=EventType.RECONCILIATION_COMPLETED,
                aggregate_type="reconciliation_run",
                aggregate_id=run.id,
                organization_id=run.organization_id,
                payload={"run_id": run.id, "status": "FAILED", "error": run.error_message},
                settings=self.settings,
            )
            raise ReconciliationError(
                f"reconciliation run failed: {exc}", details={"run_id": str(run.id)}
            ) from exc

        run.matched_count = outcome.matched
        run.mismatched_count = outcome.mismatched
        run.missing_internal_count = outcome.missing_internal
        run.missing_external_count = outcome.missing_external
        run.duplicate_count = outcome.duplicate
        run.review_count = outcome.review
        run.total_external = len(external_records)
        run.status = ReconciliationRunStatus.COMPLETED.value
        run.completed_at = utcnow()
        run.summary = {
            "matched": outcome.matched,
            "mismatched": outcome.mismatched,
            "missing_internal": outcome.missing_internal,
            "missing_external": outcome.missing_external,
            "duplicate": outcome.duplicate,
            "under_review": outcome.review,
            "match_rate": round(
                (outcome.matched / len(external_records)) if external_records else 0.0, 4
            ),
        }
        for status, count in (
            ("MATCHED", outcome.matched),
            ("MISMATCHED", outcome.mismatched),
            ("MISSING_INTERNAL", outcome.missing_internal),
            ("MISSING_EXTERNAL", outcome.missing_external),
            ("DUPLICATE", outcome.duplicate),
            ("UNDER_REVIEW", outcome.review),
        ):
            if count:
                metrics.reconciliation_items_total.labels(status=status).inc(count)

        enqueue_event(
            self.session,
            event_type=EventType.RECONCILIATION_COMPLETED,
            aggregate_type="reconciliation_run",
            aggregate_id=run.id,
            organization_id=run.organization_id,
            payload={
                "run_id": run.id,
                "reference": run.reference,
                "status": run.status,
                "summary": run.summary,
            },
            settings=self.settings,
        )
        if outcome.mismatched or outcome.missing_internal or outcome.review:
            enqueue_event(
                self.session,
                event_type=EventType.RECONCILIATION_EXCEPTION,
                aggregate_type="reconciliation_run",
                aggregate_id=run.id,
                organization_id=run.organization_id,
                payload={
                    "run_id": run.id,
                    "exceptions": outcome.mismatched + outcome.missing_internal + outcome.review,
                },
                settings=self.settings,
            )
        self.session.flush()
        return run

    def _match(self, run: ReconciliationRun, external_records: list[ExternalRecord]) -> MatchingOutcome:
        outcome = MatchingOutcome()
        internals = self._internal_records(
            run.organization_id, run.period_start, run.period_end, run.provider_code
        )
        run.total_internal = len(internals)
        run.external_total = sum((r.amount for r in external_records), Decimal(0))
        run.internal_total = sum((Decimal(p.amount) for p in internals), Decimal(0))
        run.currency = external_records[0].currency if external_records else None

        by_reference: dict[str, PaymentOrder] = {}
        for payment in internals:
            if payment.external_reference:
                by_reference[payment.external_reference] = payment
            by_reference.setdefault(payment.reference, payment)

        consumed: set[uuid.UUID] = set()
        tolerance = timedelta(seconds=run.time_tolerance_seconds)

        for record in external_records:
            candidate = by_reference.get(record.external_reference)
            if candidate is not None and candidate.id in consumed:
                self._add_item(
                    run,
                    status=ReconciliationItemStatus.DUPLICATE,
                    external=record,
                    internal=candidate,
                    reason="external reference already matched to another record",
                    strategy="EXTERNAL_ID",
                )
                outcome.duplicate += 1
                continue

            if candidate is not None:
                consumed.add(candidate.id)
                self._classify_pair(
                    run, record, candidate, strategy="EXTERNAL_ID", confidence=Decimal("1.000")
                )
                outcome = self._tally(run, outcome)
                continue

            # Secondary matching: amount + currency + time window.
            matches = [
                payment
                for payment in internals
                if payment.id not in consumed
                and payment.currency == record.currency
                and Decimal(payment.amount) == record.amount
                and abs((payment.created_at or run.period_start) - record.occurred_at) <= tolerance
            ]
            if len(matches) == 1:
                payment = matches[0]
                consumed.add(payment.id)
                self._classify_pair(
                    run,
                    record,
                    payment,
                    strategy="AMOUNT_TIME_WINDOW",
                    confidence=Decimal("0.800"),
                )
                outcome = self._tally(run, outcome)
                continue
            if len(matches) > 1:
                self._add_item(
                    run,
                    status=ReconciliationItemStatus.UNDER_REVIEW,
                    external=record,
                    internal=None,
                    reason=f"{len(matches)} internal candidates share the amount/time window; "
                    "ambiguity requires manual review",
                    strategy="AMOUNT_TIME_WINDOW",
                )
                outcome.review += 1
                continue

            # Different amount but same reference-less time window: report as
            # missing internally (value never reached our books).
            self._add_item(
                run,
                status=ReconciliationItemStatus.MISSING_INTERNAL,
                external=record,
                internal=None,
                reason="no internal payment matches this external record",
                strategy=None,
            )
            outcome.missing_internal += 1

        for payment in internals:
            if payment.id in consumed:
                continue
            self._add_item(
                run,
                status=ReconciliationItemStatus.MISSING_EXTERNAL,
                external=None,
                internal=payment,
                reason="no external record matches this internal payment",
                strategy=None,
            )
            outcome.missing_external += 1

        return outcome

    def _tally(self, run: ReconciliationRun, outcome: MatchingOutcome) -> MatchingOutcome:
        latest = list(
            self.session.execute(
                select(ReconciliationItem.status)
                .where(ReconciliationItem.run_id == run.id)
                .order_by(ReconciliationItem.created_at.desc())
                .limit(1)
            ).scalars()
        )
        if not latest:
            return outcome
        status = latest[0]
        if status == ReconciliationItemStatus.MATCHED.value:
            outcome.matched += 1
        elif status == ReconciliationItemStatus.MISMATCHED.value:
            outcome.mismatched += 1
        return outcome

    def _classify_pair(
        self,
        run: ReconciliationRun,
        record: ExternalRecord,
        payment: PaymentOrder,
        *,
        strategy: str,
        confidence: Decimal,
    ) -> ReconciliationItem:
        difference = record.amount - Decimal(payment.amount)
        currency_match = payment.currency == record.currency
        amount_match = abs(difference) <= Decimal(run.amount_tolerance)
        if amount_match and currency_match:
            return self._add_item(
                run,
                status=ReconciliationItemStatus.MATCHED,
                external=record,
                internal=payment,
                strategy=strategy,
                confidence=confidence,
            )
        reason = (
            f"amount differs by {difference} {record.currency}"
            if not amount_match
            else f"currency differs ({payment.currency} vs {record.currency})"
        )
        return self._add_item(
            run,
            status=ReconciliationItemStatus.MISMATCHED,
            external=record,
            internal=payment,
            reason=reason,
            strategy=strategy,
            confidence=confidence,
        )

    def _add_item(
        self,
        run: ReconciliationRun,
        *,
        status: ReconciliationItemStatus,
        external: ExternalRecord | None,
        internal: PaymentOrder | None,
        reason: str | None = None,
        strategy: str | None = None,
        confidence: Decimal | None = None,
    ) -> ReconciliationItem:
        time_difference = None
        if external is not None and internal is not None and internal.created_at is not None:
            time_difference = int((external.occurred_at - internal.created_at).total_seconds())
        item = ReconciliationItem(
            run_id=run.id,
            organization_id=run.organization_id,
            status=status.value,
            external_reference=external.external_reference if external else None,
            internal_reference=internal.reference if internal else None,
            external_amount=external.amount if external else None,
            internal_amount=Decimal(internal.amount) if internal else None,
            difference=(
                (external.amount - Decimal(internal.amount))
                if external is not None and internal is not None
                else None
            ),
            external_currency=external.currency if external else None,
            internal_currency=internal.currency if internal else None,
            external_occurred_at=external.occurred_at if external else None,
            internal_occurred_at=internal.created_at if internal else None,
            time_difference_seconds=time_difference,
            match_strategy=strategy,
            match_confidence=confidence,
            payment_id=internal.id if internal else None,
            exception_reason=reason,
            raw_external=external.raw if external else None,
            raw_internal=(
                {"reference": internal.reference, "amount": str(internal.amount)}
                if internal
                else None
            ),
        )
        self.session.add(item)
        self.session.flush()
        return item

    # ------------------------------------------------------------- exception
    def resolve_exception(
        self,
        *,
        item_id: uuid.UUID,
        organization_id: uuid.UUID,
        resolution: ReconciliationItemStatus,
        note: str,
        actor_id: uuid.UUID | None = None,
    ) -> ReconciliationItem:
        if resolution not in (
            ReconciliationItemStatus.RESOLVED,
            ReconciliationItemStatus.IGNORED,
            ReconciliationItemStatus.MATCHED,
            ReconciliationItemStatus.UNDER_REVIEW,
        ):
            raise ValidationError(
                "invalid resolution status", code="invalid_resolution_status"
            )
        item = self.session.get(ReconciliationItem, item_id)
        if item is None or item.organization_id != organization_id:
            raise NotFoundError(f"reconciliation item {item_id} not found")
        previous = item.status
        item.status = resolution.value
        item.resolution_note = note[:1000]
        item.resolved_at = utcnow()
        item.resolved_by = actor_id
        self.session.add(
            ReconciliationExceptionLog(
                item_id=item.id,
                action="MANUAL_RESOLUTION",
                previous_status=previous,
                new_status=resolution.value,
                note=note[:1000],
                actor_id=actor_id,
                occurred_at=utcnow(),
            )
        )
        self.session.flush()
        return item

    # ---------------------------------------------------------------- reads
    def get_run(self, run_id: uuid.UUID, organization_id: uuid.UUID) -> ReconciliationRun:
        run = self.session.get(ReconciliationRun, run_id)
        if run is None or run.organization_id != organization_id:
            raise NotFoundError(f"reconciliation run {run_id} not found")
        return run

    def list_runs(
        self,
        organization_id: uuid.UUID,
        *,
        status: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[ReconciliationRun], int]:
        from sqlalchemy import func

        conditions = [ReconciliationRun.organization_id == organization_id]
        if status:
            conditions.append(ReconciliationRun.status == status)
        total = self.session.execute(
            select(func.count(ReconciliationRun.id)).where(*conditions)
        ).scalar_one()
        rows = list(
            self.session.execute(
                select(ReconciliationRun)
                .where(*conditions)
                .order_by(ReconciliationRun.created_at.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        return rows, int(total)

    def list_items(
        self,
        run_id: uuid.UUID,
        organization_id: uuid.UUID,
        *,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ReconciliationItem]:
        self.get_run(run_id, organization_id)
        stmt = select(ReconciliationItem).where(ReconciliationItem.run_id == run_id)
        if status:
            stmt = stmt.where(ReconciliationItem.status == status)
        return list(
            self.session.execute(
                stmt.order_by(ReconciliationItem.created_at).limit(limit).offset(offset)
            ).scalars()
        )

    # ----------------------------------------------------------- convenience
    def run_with_records(
        self,
        *,
        organization_id: uuid.UUID,
        source_type: ReconciliationSource | str,
        external_records: list[ExternalRecord],
        period_start: datetime,
        period_end: datetime,
        provider_code: str | None = None,
        time_tolerance_seconds: int = 300,
        amount_tolerance: Decimal = Decimal(0),
        triggered_by: uuid.UUID | None = None,
    ) -> ReconciliationRun:
        run = self.create_run(
            organization_id=organization_id,
            source_type=source_type,
            period_start=period_start,
            period_end=period_end,
            provider_code=provider_code,
            time_tolerance_seconds=time_tolerance_seconds,
            amount_tolerance=amount_tolerance,
            triggered_by=triggered_by,
        )
        return self.execute(run=run, external_records=external_records)
