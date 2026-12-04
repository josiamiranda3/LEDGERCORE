"""Background workers: outbox relay, reservation sweeper and maintenance.

Run as a standalone process:

    python -m ledgercore.workers

Each worker loop is independent, records metrics and never dies on a single
bad unit of work: an exception is logged, counted, and the loop continues after
a bounded backoff. This is what keeps a transient provider or database hiccup
from silently stopping event delivery.
"""

from __future__ import annotations

import signal
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.orm import Session

from ledgercore import __version__
from ledgercore.config import Settings, get_settings
from ledgercore.shared.database import (
    build_engine,
    configure_database,
    get_session_factory,
    has_configured_engine,
)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.observability.logging import configure_logging, get_logger
from ledgercore.shared.observability.metrics import metrics

logger = get_logger("workers")


@dataclass
class WorkerStats:
    runs: int = 0
    failures: int = 0
    last_error: str | None = None
    last_run_at: datetime | None = None
    processed: int = 0

    def as_dict(self) -> dict:
        return {
            "runs": self.runs,
            "failures": self.failures,
            "last_error": self.last_error,
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
            "processed": self.processed,
        }


class BaseWorker(threading.Thread):
    """A supervised background loop with graceful shutdown."""

    name: str = "worker"

    def __init__(self, settings: Settings, stop_event: threading.Event) -> None:
        super().__init__(name=self.name, daemon=True)
        self.settings = settings
        self.stop_event = stop_event
        self.stats = WorkerStats()

    # ------------------------------------------------------------------ hooks
    def run_once(self, session: Session) -> int:
        """Perform one unit of work; return how many items were processed."""
        raise NotImplementedError

    @property
    def interval_seconds(self) -> float:
        return 1.0

    # ---------------------------------------------------------------- driver
    def run(self) -> None:
        logger.info("worker.started", worker=self.name)
        backoff = 1.0
        while not self.stop_event.is_set():
            started = time.perf_counter()
            session = get_session_factory()()
            try:
                processed = self.run_once(session)
                session.commit()
                self.stats.runs += 1
                self.stats.processed += processed
                self.stats.last_run_at = utcnow()
                metrics.worker_runs_total.labels(worker=self.name, outcome="ok").inc()
                backoff = 1.0
            except Exception as exc:
                session.rollback()
                self.stats.failures += 1
                self.stats.last_error = f"{type(exc).__name__}: {exc}"[:400]
                metrics.worker_runs_total.labels(worker=self.name, outcome="error").inc()
                metrics.worker_failures_total.labels(worker=self.name).inc()
                logger.exception("worker.iteration_failed", worker=self.name)
                backoff = min(backoff * 2, 60.0)
            finally:
                session.close()
                metrics.worker_duration.labels(worker=self.name).observe(
                    time.perf_counter() - started
                )
            # Interruptible sleep so shutdown is immediate.
            self.stop_event.wait(self.interval_seconds if backoff == 1.0 else backoff)
        logger.info("worker.stopped", worker=self.name, stats=self.stats.as_dict())


class OutboxWorker(BaseWorker):
    """Drains the transactional outbox and refreshes backlog metrics."""

    name = "outbox_publisher"

    def __init__(self, settings: Settings, stop_event: threading.Event) -> None:
        super().__init__(settings, stop_event)
        from ledgercore.workers.handlers import build_handlers

        self.handlers = build_handlers(settings)

    @property
    def interval_seconds(self) -> float:
        return self.settings.outbox_poll_interval_seconds

    def run_once(self, session: Session) -> int:
        from ledgercore.shared.events.outbox import OutboxPublisher

        publisher = OutboxPublisher(session, handlers=self.handlers, settings=self.settings)
        published = publisher.publish_batch()
        publisher.refresh_metrics()
        return published


class ReservationSweeperWorker(BaseWorker):
    """Expires reservations whose TTL elapsed, releasing the hold exactly once."""

    name = "reservation_sweeper"

    @property
    def interval_seconds(self) -> float:
        return 5.0

    def run_once(self, session: Session) -> int:
        from ledgercore.modules.reservations.service import ReservationService

        return ReservationService(session, self.settings).expire_due(
            limit=self.settings.reservation_sweep_batch_size
        )


class MaintenanceWorker(BaseWorker):
    """Housekeeping: expired idempotency records and revoked token pruning."""

    name = "maintenance"

    @property
    def interval_seconds(self) -> float:
        return 60.0

    def run_once(self, session: Session) -> int:
        from ledgercore.modules.idempotency.service import IdempotencyEngine
        from ledgercore.modules.identity.service import IdentityService

        purged = IdempotencyEngine(session, self.settings).purge_expired(limit=500)
        tokens = IdentityService(session, self.settings).purge_expired_tokens()
        if purged or tokens:
            logger.info("maintenance.purged", idempotency=purged, tokens=tokens)
        return purged + tokens


class OutboxHeartbeatWorker(BaseWorker):
    """Publishes outbox backlog gauges even when the relay is idle."""

    name = "outbox_heartbeat"

    @property
    def interval_seconds(self) -> float:
        return self.settings.worker_metrics_interval_seconds

    def run_once(self, session: Session) -> int:
        from ledgercore.shared.events.outbox import OutboxPublisher

        publisher = OutboxPublisher(session, settings=self.settings)
        publisher.refresh_metrics()
        count, age = publisher.backlog()
        if count:
            logger.info("outbox.backlog", pending=count, oldest_age_seconds=round(age, 2))
        return 0


@dataclass
class WorkerRuntime:
    """Owns the worker threads and their shutdown event."""

    settings: Settings
    stop_event: threading.Event = field(default_factory=threading.Event)
    workers: list[BaseWorker] = field(default_factory=list)
    _installed_signals: list[int] = field(default_factory=list)

    def build(self) -> list[BaseWorker]:
        workers: list[BaseWorker] = [
            OutboxWorker(self.settings, self.stop_event),
            ReservationSweeperWorker(self.settings, self.stop_event),
            MaintenanceWorker(self.settings, self.stop_event),
            OutboxHeartbeatWorker(self.settings, self.stop_event),
        ]
        # The intelligence worker is strictly additive. It only starts when the
        # AI layer is enabled, and its absence never affects financial
        # processing. It is deliberately last so the core workers get the first
        # claim on outbox rows.
        if self.settings.ai_enabled and self.settings.ai_worker_enabled:
            from ledgercore.modules.intelligence.worker import IntelligenceWorker

            workers.append(IntelligenceWorker(self.settings, self.stop_event))
        return workers

    def start(self) -> None:
        self.workers = self.build()
        for worker in self.workers:
            worker.start()
        logger.info("runtime.started", workers=[w.name for w in self.workers])

    def stop(self) -> None:
        self.stop_event.set()
        for worker in self.workers:
            worker.join(timeout=10)
        logger.info("runtime.stopped")

    def install_signal_handlers(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, self._handle_signal)
                self._installed_signals.append(int(sig))
            except (ValueError, OSError):  # pragma: no cover - not main thread / unsupported
                continue

    def _handle_signal(self, signum: int, _frame: object) -> None:  # pragma: no cover
        logger.info("runtime.signal", signal=signum)
        self.stop()

    def snapshot(self) -> dict:
        return {
            "version": __version__,
            "workers": [
                {"name": w.name, "alive": w.is_alive(), **w.stats.as_dict()}
                for w in self.workers
            ],
        }

    def run_forever(self) -> None:  # pragma: no cover - blocking entrypoint
        self.start()
        try:
            while not self.stop_event.wait(1.0):
                pass
        finally:
            self.stop()


def main(argv: list[str] | None = None) -> int:
    """Run all workers until interrupted, or execute a single cycle with --once."""
    import argparse

    parser = argparse.ArgumentParser(prog="ledgercore.workers", description="LEDGERCORE workers")
    parser.add_argument("--once", action="store_true", help="run one cycle of every worker and exit")
    parser.add_argument(
        "--only", default=None, help="run a single worker by name (outbox_publisher, ...)"
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(settings)
    if not has_configured_engine():
        configure_database(build_engine(settings))

    runtime = WorkerRuntime(settings)
    logger.info("runtime.booting", version=__version__, environment=settings.environment)

    if args.once:
        # Deterministic, single-pass execution used by CI and smoke tests.
        total = 0
        for worker in runtime.build():
            if args.only and worker.name != args.only:
                continue
            session = get_session_factory()()
            try:
                total += worker.run_once(session)
                session.commit()
            except Exception:
                session.rollback()
                logger.exception("worker.once_failed", worker=worker.name)
                return 1
            finally:
                session.close()
        logger.info("runtime.once_completed", processed=total)
        return 0

    runtime.install_signal_handlers()
    runtime.run_forever()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
