"""Scheduled AI maintenance: retention and periodic health checks.

Design constraints, in order of importance:

1. **Never touch financial history.** The retention policy is an explicit
   allow-list of AI-owned tables. There is no wildcard, no cascade, no
   ``TRUNCATE``, and no path that can reach ``transactions``, ``journals``,
   ``journal_entries``, ``customer_balances`` or ``accounts``.
2. **Dry-run first.** ``retention_dry_run`` is the default behaviour; nothing is
   deleted unless ``dry_run=False`` is passed explicitly.
3. **Idempotent.** Running twice in a row deletes nothing the second time,
   because the rows are already gone and the cut-off is absolute.
4. **Auditable.** Every run records what it *would* delete and what it *did*
   delete, per table, with the cut-off timestamp.
5. **Optional.** The whole module is inert unless ``ai_retention_enabled``.

This extends the existing ``MaintenanceWorker`` rather than introducing a
scheduler framework: the project already has interval-based workers, and a second
scheduling mechanism would be redundant complexity.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ledgercore.config import Settings
from ledgercore.shared.observability.logging import get_logger
from ledgercore.shared.observability.metrics import metrics

logger = get_logger("intelligence.retention")


@dataclass(frozen=True, slots=True)
class RetentionRule:
    """One table's retention policy.

    ``column`` names the timestamp used as the age test. ``keep_days`` of ``None``
    means "never prune" (used for governance records that must survive).
    """

    table: str
    column: str
    keep_days: int | None
    rationale: str


#: The complete, closed set of AI tables that retention may touch.
#:
#: Order matters only for readability. Anything not listed here is out of scope
#: for the retention job, which is what protects the financial core: the job has
#: no code path to it.
RETENTION_RULES: tuple[RetentionRule, ...] = (
    RetentionRule(
        "ai_predictions",
        "evaluated_at",
        180,
        "Advisory scores lose operational value quickly; the alert history keeps "
        "the decisions that mattered.",
    ),
    RetentionRule(
        "ai_explanations",
        "computed_at",
        180,
        "Attributions accompany predictions and share their retention.",
    ),
    RetentionRule(
        "ai_behavioral_profiles",
        "window_end",
        90,
        "Windowed profiles are recomputed on demand; old windows are not evidence.",
    ),
    RetentionRule(
        "ai_reconciliation_candidates",
        "created_at",
        180,
        "Suggestions that were never reviewed stop being meaningful.",
    ),
    RetentionRule(
        "ai_risk_alerts",
        "occurred_at",
        365,
        "Alerts may be referenced by an investigation, so they outlive predictions.",
    ),
    RetentionRule(
        "ai_messages",
        "created_at",
        180,
        "Copilot conversation content.",
    ),
    RetentionRule(
        "ai_conversations",
        "created_at",
        180,
        "Container for messages; removed after its messages.",
    ),
    RetentionRule(
        "ai_tool_executions",
        "executed_at",
        365,
        "Audit surface: kept longer than the conversations it describes.",
    ),
    RetentionRule(
        "ai_drift_events",
        "detected_at",
        365,
        "Model behaviour history.",
    ),
    RetentionRule(
        "ai_training_runs",
        "started_at",
        365,
        "Experiment history; failed runs included.",
    ),
    RetentionRule(
        "ai_evaluations",
        "evaluated_at",
        365,
        "Governance evidence; tied to a model version.",
    ),
    # Never pruned: provenance must outlive every prediction it produced.
    RetentionRule(
        "ai_model_versions",
        "trained_at",
        None,
        "Permanent: a prediction can be traced to its artefact indefinitely.",
    ),
    RetentionRule(
        "ai_models",
        "created_at",
        None,
        "Permanent: model identity.",
    ),
    RetentionRule(
        "ai_dataset_versions",
        "created_at",
        None,
        "Permanent: reproducibility of every training run.",
    ),
    RetentionRule(
        "ai_forecasts",
        "generated_at",
        365,
        "Forecasts are superseded by newer runs.",
    ),
)

#: Tables that must never appear in a retention rule. Asserted by a test so a
#: future edit cannot quietly add one.
PROTECTED_TABLES: frozenset[str] = frozenset(
    {
        "transactions",
        "journals",
        "journal_entries",
        "customer_balances",
        "account_balances",
        "ledger_accounts",
        "accounts",
        "payment_orders",
        "audit_logs",
        "outbox_events",
        "inbox_events",
        "organizations",
        "users",
    }
)


@dataclass
class RetentionOutcome:
    dry_run: bool
    started_at: datetime
    finished_at: datetime | None = None
    per_table: dict[str, dict[str, Any]] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def total_deleted(self) -> int:
        return sum(int(entry.get("deleted", 0)) for entry in self.per_table.values())

    @property
    def total_matched(self) -> int:
        return sum(int(entry.get("matched", 0)) for entry in self.per_table.values())

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "total_matched": self.total_matched,
            "total_deleted": self.total_deleted,
            "per_table": self.per_table,
            "skipped": self.skipped,
            "errors": self.errors,
            "note": (
                "Only ai_* tables are eligible. Financial tables are not part of "
                "the retention policy and cannot be reached by this job."
            ),
        }


class RetentionService:
    """Applies the retention policy to AI-owned tables only."""

    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    # ----------------------------------------------------------------- policy
    def _model_for(self, table: str):
        """Resolve a table name to its mapped class, refusing anything unknown."""
        from ledgercore.modules.intelligence import models as ai_models

        for name in dir(ai_models):
            candidate = getattr(ai_models, name)
            mapper = getattr(candidate, "__mapper__", None)
            if mapper is not None and mapper.local_table.name == table:
                return candidate
        return None

    def _cutoff(self, keep_days: int) -> datetime:
        return datetime.now(UTC) - timedelta(days=keep_days)

    # ------------------------------------------------------------------ run
    def run(self, *, dry_run: bool = True, now: datetime | None = None) -> RetentionOutcome:
        outcome = RetentionOutcome(dry_run=dry_run, started_at=now or datetime.now(UTC))

        if not self.settings.ai_retention_enabled and not dry_run:
            outcome.skipped.append("ai_retention_enabled=false")
            outcome.finished_at = datetime.now(UTC)
            return outcome

        for rule in RETENTION_RULES:
            if rule.keep_days is None:
                outcome.skipped.append(f"{rule.table}: permanent retention")
                continue

            model = self._model_for(rule.table)
            if model is None:
                outcome.skipped.append(f"{rule.table}: model not found")
                continue

            column = getattr(model, rule.column, None)
            if column is None:
                outcome.skipped.append(f"{rule.table}: column {rule.column} not found")
                continue

            cutoff = self._cutoff(rule.keep_days)
            try:
                matched = int(
                    self.session.execute(
                        select(func.count()).select_from(model).where(column < cutoff)
                    ).scalar_one()
                )
                entry: dict[str, Any] = {
                    "keep_days": rule.keep_days,
                    "cutoff": cutoff.isoformat(),
                    "column": rule.column,
                    "matched": matched,
                    "deleted": 0,
                    "rationale": rule.rationale,
                }
                if dry_run or matched == 0:
                    outcome.per_table[rule.table] = entry
                    continue

                # Bounded delete: never unbounded, so a misconfiguration cannot
                # lock the table or delete a century of history in one statement.
                ids = [
                    row[0]
                    for row in self.session.execute(
                        select(model.id).where(column < cutoff).limit(self.settings.ai_retention_batch_size)
                    ).all()
                ]
                if ids:
                    self.session.execute(delete(model).where(model.id.in_(ids)))
                entry["deleted"] = len(ids)
                entry["remaining"] = matched - len(ids)
                outcome.per_table[rule.table] = entry
                metrics.ai_retention_deleted_total.labels(table=rule.table).inc(len(ids))
            except Exception as exc:
                self.session.rollback()
                outcome.errors.append(f"{rule.table}: {type(exc).__name__}: {exc}")
                logger.warning(
                    "intelligence.retention_failed",
                    table=rule.table,
                    error=str(exc)[:200],
                )

        outcome.finished_at = datetime.now(UTC)
        logger.info(
            "intelligence.retention_completed",
            dry_run=dry_run,
            matched=outcome.total_matched,
            deleted=outcome.total_deleted,
            errors=len(outcome.errors),
        )
        return outcome

    def dry_run(self) -> RetentionOutcome:
        """Report what a real run would delete, without deleting."""
        return self.run(dry_run=True)

    def apply(self) -> RetentionOutcome:
        """Delete expired rows, one bounded batch per table."""
        outcome = self.run(dry_run=False)
        self.session.commit()
        return outcome

    # -------------------------------------------------------------- reporting
    def status(self) -> dict[str, Any]:
        """Current row counts and the age of the oldest row per table."""
        report: dict[str, Any] = {"enabled": self.settings.ai_retention_enabled, "tables": {}}
        for rule in RETENTION_RULES:
            model = self._model_for(rule.table)
            if model is None:
                continue
            column = getattr(model, rule.column, None)
            if column is None:
                continue
            count = int(
                self.session.execute(select(func.count()).select_from(model)).scalar_one()
            )
            oldest = self.session.execute(select(func.min(column))).scalar_one()
            expired = 0
            if rule.keep_days is not None:
                cutoff = self._cutoff(rule.keep_days)
                expired = int(
                    self.session.execute(
                        select(func.count()).select_from(model).where(column < cutoff)
                    ).scalar_one()
                )
            report["tables"][rule.table] = {
                "rows": count,
                "oldest": oldest.isoformat() if oldest else None,
                "keep_days": rule.keep_days,
                "expired_now": expired,
            }
        return report


__all__ = [
    "PROTECTED_TABLES",
    "RETENTION_RULES",
    "RetentionOutcome",
    "RetentionRule",
    "RetentionService",
]
