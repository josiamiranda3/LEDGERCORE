
"""Shared pytest fixtures.

Integration tests run against a real PostgreSQL database
(``LEDGERCORE_TEST_DATABASE_URL``). Each test gets a schema that is created and
dropped around it, so tests never leak state into each other.

AI features are disabled by default in the shared test configuration.
Tests that need AI capabilities must explicitly enable them with model_copy().
This prevents CI job environment variables from changing default-behaviour
tests.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from decimal import Decimal

import pytest

os.environ.setdefault(
    "LEDGERCORE_TEST_DATABASE_URL",
    "postgresql+psycopg://ledgercore:ledgercore_dev@127.0.0.1:55432/ledgercore_test",
)
os.environ.setdefault("LEDGERCORE_ENVIRONMENT", "test")
os.environ.setdefault("LEDGERCORE_LOG_LEVEL", "ERROR")
os.environ.setdefault("LEDGERCORE_LOG_JSON", "false")
os.environ.setdefault("LEDGERCORE_RATE_LIMIT_ENABLED", "false")
os.environ.setdefault("LEDGERCORE_OTEL_ENABLED", "false")
os.environ.setdefault(
    "LEDGERCORE_SECRET_KEY",
    "test-secret-key-with-at-least-32-characters-long",
)
os.environ.setdefault("LEDGERCORE_IDEMPOTENCY_TTL_HOURS", "24")

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from ledgercore.config import Settings
from ledgercore.models_registry import Base

TEST_DB_URL = os.environ["LEDGERCORE_TEST_DATABASE_URL"]


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "integration: requires a live PostgreSQL instance",
    )


def _database_reachable() -> bool:
    """Check whether the configured PostgreSQL test database is reachable."""
    engine = create_engine(TEST_DB_URL, pool_pre_ping=True)

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
    finally:
        engine.dispose()


DB_AVAILABLE = _database_reachable()

requires_db = pytest.mark.skipif(
    not DB_AVAILABLE,
    reason=f"PostgreSQL is not reachable at {TEST_DB_URL}",
)


@pytest.fixture(scope="session")
def test_settings() -> Settings:
    """Return an isolated test configuration with optional AI features off.

    Explicit constructor values take precedence over environment variables.
    Individual AI tests must opt in using model_copy(update={...}).
    """
    return Settings(
        environment="test",
        ai_enabled=False,
        ai_copilot_enabled=False,
        ai_worker_enabled=False,
        ai_mlflow_enabled=False,
        ai_auto_activate_models=False,
        secret_key="test-secret-key-with-at-least-32-characters-long",
    )


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    if not DB_AVAILABLE:
        pytest.skip("PostgreSQL is not reachable")

    initial_engine = create_engine(
        TEST_DB_URL,
        pool_pre_ping=True,
        future=True,
    )

    # A dedicated schema per test session keeps parallel runs isolated.
    schema = f"test_{uuid.uuid4().hex[:12]}"

    with initial_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))

    initial_engine.dispose()

    test_engine = create_engine(
        TEST_DB_URL,
        pool_pre_ping=True,
        future=True,
        connect_args={"options": f"-csearch_path={schema}"},
    )

    Base.metadata.create_all(test_engine)

    # Install the same database guards the Alembic migration installs, so the
    # tested schema matches the deployed one.
    from ledgercore.shared.database.guards import install_guards

    with test_engine.begin() as conn:
        install_guards(conn)

    yield test_engine

    test_engine.dispose()

    cleanup_engine = create_engine(
        TEST_DB_URL,
        future=True,
    )

    with cleanup_engine.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))

    cleanup_engine.dispose()


@pytest.fixture(scope="session")
def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
        future=True,
    )


@pytest.fixture()
def session(engine: Engine) -> Iterator[Session]:
    """A clean session per test.

    Tables are truncated between tests (CASCADE) to keep them independent while
    reusing the schema, which is much faster than recreating it.
    """
    factory = sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
        future=True,
    )

    sess = factory()

    try:
        yield sess
    finally:
        sess.rollback()
        sess.close()

        from sqlalchemy import inspect

        with engine.begin() as conn:
            table_names = [
                table
                for table in inspect(conn).get_table_names()
                if table != "alembic_version"
            ]

            if table_names:
                joined = ", ".join(
                    f'"{table}"'
                    for table in table_names
                )
                conn.execute(
                    text(
                        f"TRUNCATE {joined} "
                        "RESTART IDENTITY CASCADE"
                    )
                )


@pytest.fixture()
def reference_data(
    session: Session,
    test_settings: Settings,
) -> dict:
    """Seed currencies, providers, risk rules and roles."""
    from ledgercore.bootstrap import bootstrap_reference_data

    result = bootstrap_reference_data(
        session,
        test_settings,
    )

    session.commit()

    return {
        "currencies": result.currencies,
        "providers": result.providers,
        "risk_rules": result.risk_rules,
        "roles": result.roles,
    }


@pytest.fixture()
def tenant(
    session: Session,
    test_settings: Settings,
    reference_data: dict,
) -> dict:
    """A fully provisioned organization with a user and two funded accounts."""

    from ledgercore.modules.accounts.service import AccountService
    from ledgercore.modules.identity.service import IdentityService
    from ledgercore.modules.organizations.service import OrganizationService
    from ledgercore.modules.transactions.service import TransactionService

    identity = IdentityService(
        session,
        test_settings,
    )

    user = identity.register(
        email=f"owner-{uuid.uuid4().hex[:8]}@example.com",
        password="Str0ngPassw0rd!",
        full_name="Test Owner",
    )

    organizations = OrganizationService(
        session,
        test_settings,
    )

    organization = organizations.create(
        slug=f"org-{uuid.uuid4().hex[:10]}",
        legal_name="Test Organization",
        functional_currency="BRL",
        owner_user_id=user.id,
    )

    identity.assign_role(
        user_id=user.id,
        role_code="OWNER",
        organization_id=organization.id,
    )

    from ledgercore.bootstrap import bootstrap_organization

    # Fee rules are seeded per-tenant in production, but tests that exercise
    # pricing need a clean slate to assert exact resolution.
    bootstrap_organization(
        session,
        organization.id,
        settings=test_settings,
        with_fee_rules=False,
    )

    session.flush()

    accounts = AccountService(
        session,
        test_settings,
    )

    alice = accounts.create(
        organization_id=organization.id,
        account_type="CHECKING",
        currency="BRL",
        display_name="Alice Checking",
    )

    bob = accounts.create(
        organization_id=organization.id,
        account_type="WALLET",
        currency="BRL",
        display_name="Bob Wallet",
    )

    transactions = TransactionService(
        session,
        test_settings,
    )

    transactions.create_deposit(
        organization_id=organization.id,
        account_id=alice.id,
        amount=Decimal("10000.00"),
        currency="BRL",
        description="seed",
    )

    transactions.create_deposit(
        organization_id=organization.id,
        account_id=bob.id,
        amount=Decimal("5000.00"),
        currency="BRL",
        description="seed",
    )

    session.commit()

    return {
        "organization": organization,
        "organization_id": organization.id,
        "user": user,
        "alice": alice,
        "bob": bob,
        "accounts": accounts,
        "transactions": transactions,
    }


@pytest.fixture()
def api_client(
    engine: Engine,
    test_settings: Settings,
) -> Iterator:
    """A TestClient wired to the test engine."""
    from fastapi.testclient import TestClient

    from ledgercore.main import create_app
    from ledgercore.shared.database import configure_database

    configure_database(engine)

    app = create_app(test_settings)

    with TestClient(
        app,
        raise_server_exceptions=False,
    ) as client:
        yield client


@pytest.fixture()
def auth_headers(
    api_client,
    tenant,
) -> dict:
    """Register the tenant owner in the API and return authorized headers."""
    response = api_client.post(
        "/api/v1/auth/login",
        json={
            "email": tenant["user"].email,
            "password": "Str0ngPassw0rd!",
            "organization_id": str(tenant["organization_id"]),
        },
    )

    assert response.status_code == 200, response.text

    return {
        "Authorization": f"Bearer {response.json()['access_token']}"
    }
