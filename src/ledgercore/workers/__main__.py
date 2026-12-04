"""Entry point for ``python -m ledgercore.workers``.

The container entrypoint (and the README) document ``python -m ledgercore.workers``
to start the background workers. That only works if the package exposes a
``__main__`` module; without one Python fails with::

    No module named ledgercore.workers.__main__; 'ledgercore.workers' is a package
    and cannot be directly executed

which is exactly what the Docker stack did before this file existed.

Exit codes: ``0`` on a clean shutdown, ``130`` when interrupted by Ctrl+C.
"""

from __future__ import annotations

import signal
import sys
import threading

from ledgercore.config import get_settings
from ledgercore.shared.observability.logging import configure_logging, get_logger


def main() -> int:
    from ledgercore.workers import WorkerRuntime

    settings = get_settings()
    configure_logging(settings)
    logger = get_logger("intelligence.workers.cli")

    stop_event = threading.Event()

    def _handle(signum: int, _frame: object) -> None:
        logger.info("workers.signal_received", signal=signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    runtime = WorkerRuntime(settings=settings, stop_event=stop_event)
    # Signal handlers are installed here rather than by the runtime so that the
    # same stop_event drives both the worker loops and this supervisor loop.
    runtime.start()
    logger.info(
        "workers.started",
        workers=[worker.name for worker in runtime.workers],
    )
    try:
        while not stop_event.is_set():
            stop_event.wait(1.0)
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        stop_event.set()
    finally:
        runtime.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
