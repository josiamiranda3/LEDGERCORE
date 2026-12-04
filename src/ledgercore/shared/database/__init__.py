"""Database engine, session management and the shared declarative base."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from ledgercore.config import Settings, get_settings
from ledgercore.shared.database.orm import NAMING_CONVENTION, Base

__all__ = [
    "NAMING_CONVENTION",
    "Base",
    "build_engine",
    "check_database",
    "configure_database",
    "get_db",
    "get_engine",
    "get_session_factory",
    "session_scope",
]

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def build_engine(settings: Settings | None = None, *, url: str | None = None) -> Engine:
    """Create a SQLAlchemy engine with production-sane defaults."""
    settings = settings or get_settings()
    target_url = url or settings.database_url
    is_sqlite = target_url.startswith("sqlite")
    kwargs: dict[str, Any] = {"echo": settings.db_echo, "pool_pre_ping": True, "future": True}
    if is_sqlite:
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs.update(
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_recycle=settings.db_pool_recycle_seconds,
            connect_args={
                "options": (
                    f"-c statement_timeout={settings.db_statement_timeout_ms} "
                    f"-c lock_timeout={settings.db_lock_timeout_ms} "
                    "-c idle_in_transaction_session_timeout=60000 "
                    "-c timezone=UTC"
                ),
                "application_name": "ledgercore",
            },
        )
    engine = create_engine(target_url, **kwargs)

    if not is_sqlite:

        @event.listens_for(engine, "connect")
        def _set_utc(dbapi_connection: Any, _record: Any) -> None:  # pragma: no cover - driver hook
            with dbapi_connection.cursor() as cursor:
                cursor.execute("SET TIME ZONE 'UTC'")

    return engine


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = build_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(
            bind=get_engine(), autoflush=False, expire_on_commit=False, future=True
        )
    return _session_factory


def configure_database(engine: Engine) -> None:
    """Point the process-wide session factory at ``engine`` (tests, workers)."""
    global _engine, _session_factory
    _engine = engine
    _session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def has_configured_engine() -> bool:
    """True when an engine was already installed (e.g. by a test harness)."""
    return _engine is not None


@contextmanager
def session_scope(factory: sessionmaker[Session] | None = None) -> Iterator[Session]:
    """Transactional scope: commit on success, roll back on error."""
    factory = factory or get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a request-scoped session."""
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


def check_database(engine: Engine | None = None) -> tuple[bool, str]:
    """Liveness probe for PostgreSQL."""
    engine = engine or get_engine()
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, "ok"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
