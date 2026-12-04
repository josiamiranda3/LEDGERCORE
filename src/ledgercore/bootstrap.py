"""System bootstrap: seed currencies, chart of accounts, providers and demo data.

Every function here is idempotent so it can run on every startup (or from the
CLI) without duplicating reference data.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import AccountType
from ledgercore.modules.accounts.service import AccountService
from ledgercore.modules.currencies.service import CurrencyService
from ledgercore.modules.fees.models import FeeCalculationType
from ledgercore.modules.fees.service import FeeService
from ledgercore.modules.identity.service import IdentityService
from ledgercore.modules.ledger.service import LedgerService
from ledgercore.modules.limits.models import LimitScope, LimitWindow
from ledgercore.modules.limits.service import LimitService
from ledgercore.modules.organizations.models import MemberRole, OrganizationType
from ledgercore.modules.organizations.service import OrganizationService
from ledgercore.modules.payments.providers import ensure_default_providers
from ledgercore.modules.risk.service import RiskService
from ledgercore.modules.transactions.service import TransactionService
from ledgercore.shared.observability.logging import get_logger

logger = get_logger("bootstrap")


@dataclass(slots=True)
class BootstrapResult:
    currencies: int
    rate_sources: int
    exchange_rates: int
    ledger_accounts: int
    providers: int
    risk_rules: int
    roles: int


def bootstrap_reference_data(session: Session, settings: Settings | None = None) -> BootstrapResult:
    """Seed everything that must exist before any tenant can operate."""
    settings = settings or get_settings()
    currency_service = CurrencyService(session, settings)
    currencies = currency_service.seed_default_currencies()
    sources = currency_service.seed_default_sources()
    rates = currency_service.seed_default_rates()
    providers = ensure_default_providers(session, settings)
    risk_rules = RiskService(session, settings).seed_default_rules(None)
    roles = IdentityService(session, settings).ensure_roles()
    session.flush()
    logger.info(
        "bootstrap.reference_data",
        currencies=len(currencies),
        rate_sources=len(sources),
        exchange_rates=len(rates),
        providers=len(providers),
        risk_rules=len(risk_rules),
        roles=len(roles),
    )
    return BootstrapResult(
        currencies=len(currencies),
        rate_sources=len(sources),
        exchange_rates=len(rates),
        ledger_accounts=0,
        providers=len(providers),
        risk_rules=len(risk_rules),
        roles=len(roles),
    )


def bootstrap_organization(
    session: Session,
    organization_id: uuid.UUID,
    *,
    settings: Settings | None = None,
    with_products: bool = True,
    with_fee_rules: bool = True,
    with_risk_rules: bool = True,
) -> dict[str, object]:
    """Provision the chart of accounts and default configuration for a tenant."""
    settings = settings or get_settings()
    ledger = LedgerService(session, settings)
    chart = ledger.ensure_standard_chart(organization_id, settings.functional_currency)

    product_service = AccountService(session, settings)
    products: list[str] = []
    if with_products:
        specs: list[tuple[str, str, AccountType, bool, Decimal | None]] = [
            ("CHECKING_STD", "Standard Checking", AccountType.CHECKING, False, None),
            ("SAVINGS_STD", "Standard Savings", AccountType.SAVINGS, False, None),
            ("WALLET_STD", "Digital Wallet", AccountType.WALLET, False, None),
            ("MERCHANT_STD", "Merchant Account", AccountType.MERCHANT, False, None),
        ]
        from sqlalchemy import select

        from ledgercore.modules.accounts.models import AccountProduct

        for code, name, account_type, overdraft, limit in specs:
            existing_product = session.execute(
                select(AccountProduct).where(
                    AccountProduct.code == code, AccountProduct.organization_id == organization_id
                )
            ).scalar_one_or_none()
            if existing_product is None:
                product_service.create_product(
                    organization_id=organization_id,
                    code=code,
                    name=name,
                    account_type=account_type,
                    currency=settings.functional_currency,
                    allows_overdraft=overdraft,
                    overdraft_limit=limit,
                    per_transaction_limit=Decimal("500000.00"),
                    daily_limit=Decimal("1000000.00"),
                    monthly_limit=Decimal("10000000.00"),
                )
            products.append(code)

    if with_fee_rules:
        fee_service = FeeService(session, settings)
        from sqlalchemy import select

        from ledgercore.modules.fees.models import FeeRule

        existing_rule = session.execute(
            select(FeeRule).where(
                FeeRule.organization_id == organization_id, FeeRule.code == "TRANSFER_STD"
            )
        ).scalar_one_or_none()
        if existing_rule is None:
            fee_service.create_rule(
                organization_id=organization_id,
                code="TRANSFER_STD",
                name="Standard transfer fee",
                currency=settings.functional_currency,
                calculation_type=FeeCalculationType.PERCENTAGE,
                percentage_rate=Decimal("0.005"),
                minimum_fee=Decimal("0.50"),
                maximum_fee=Decimal("25.00"),
                transaction_type="INTERNAL_TRANSFER",
                description="0.5% with a R$0,50 floor and R$25,00 cap",
            )
        existing_fx = session.execute(
            select(FeeRule).where(
                FeeRule.organization_id == organization_id, FeeRule.code == "PAYMENT_STD"
            )
        ).scalar_one_or_none()
        if existing_fx is None:
            fee_service.create_rule(
                organization_id=organization_id,
                code="PAYMENT_STD",
                name="Payment processing fee",
                currency=settings.functional_currency,
                calculation_type=FeeCalculationType.MIXED,
                fixed_amount=Decimal("0.30"),
                percentage_rate=Decimal("0.0199"),
                transaction_type="PAYMENT",
                description="Fixed R$0,30 plus 1.99%",
            )

    if with_risk_rules:
        RiskService(session, settings).seed_default_rules(organization_id)

    limit_service = LimitService(session, settings)
    from sqlalchemy import select

    from ledgercore.modules.limits.models import TransactionLimit

    for scope, window, amount in (
        (LimitScope.ORGANIZATION, LimitWindow.DAILY, Decimal("5000000.00")),
        (LimitScope.ORGANIZATION, LimitWindow.PER_TRANSACTION, Decimal("500000.00")),
    ):
        existing_limit = session.execute(
            select(TransactionLimit).where(
                TransactionLimit.organization_id == organization_id,
                TransactionLimit.scope == scope.value,
                TransactionLimit.scope_id == organization_id,
                TransactionLimit.limit_window == window.value,
                TransactionLimit.transaction_type.is_(None),
            )
        ).scalar_one_or_none()
        if existing_limit is None:
            limit_service.create_limit(
                organization_id=organization_id,
                scope=scope,
                scope_id=organization_id,
                currency=settings.functional_currency,
                window=window,
                max_amount=amount,
                priority=50,
            )

    session.flush()
    return {
        "ledger_accounts": len(chart),
        "products": products,
        "functional_currency": settings.functional_currency,
    }


def _audit_bootstrap(
    session: Session, settings: Settings, organization, user
) -> None:
    """Record the provisioning of a demo tenant in the audit trail."""
    from ledgercore.modules.audit.service import AuditService

    AuditService(session, settings).record(
        action="organization.provisioned",
        resource_type="organization",
        resource_id=organization.id,
        organization_id=organization.id,
        actor_id=user.id,
        actor_type="SYSTEM",
        after_state={
            "slug": organization.slug,
            "functional_currency": organization.functional_currency,
            "chart": "standard",
            "origin": "bootstrap_demo_tenant",
        },
        justification="local demo bootstrap",
    )
    session.flush()


def bootstrap_demo_tenant(
    session: Session,
    *,
    settings: Settings | None = None,
    email: str = "demo@example.com",
    password: str = "Demo#Ledger2024",
    organization_slug: str = "ledgercore-demo",
) -> dict[str, object]:
    """Create a complete, documented local demo tenant."""
    settings = settings or get_settings()
    identity = IdentityService(session, settings)
    organizations = OrganizationService(session, settings)

    user = identity.find_by_email(email)
    if user is None:
        user = identity.register(
            email=email, password=password, full_name="LEDGERCORE Demo Operator", email_verified=True
        )

    organization = organizations.find_by_slug(organization_slug)
    if organization is None:
        organization = organizations.create(
            slug=organization_slug,
            legal_name="LEDGERCORE Demo Fintech Ltda.",
            trade_name="LedgerCore Demo",
            organization_type=OrganizationType.FINTECH,
            country_code="BR",
            functional_currency=settings.functional_currency,
            owner_user_id=user.id,
        )
    else:
        existing_membership = [
            m for m in organizations.memberships(organization.id) if m.user_id == user.id
        ]
        if not existing_membership:
            organizations.add_member(
                organization_id=organization.id, user_id=user.id, role=MemberRole.OWNER
            )

    identity.assign_role(
        user_id=user.id,
        role_code="OWNER",
        organization_id=organization.id,
        granted_by=user.id,
    )
    bootstrap_organization(session, organization.id, settings=settings)

    accounts = AccountService(session, settings)
    ledger = LedgerService(session, settings)
    transactions = TransactionService(session, settings)

    from sqlalchemy import select

    from ledgercore.modules.accounts.models import Account

    def _ensure_account(number_hint: str, display_name: str, account_type: AccountType) -> Account:
        existing = session.execute(
            select(Account).where(
                Account.organization_id == organization.id, Account.display_name == display_name
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        return accounts.create(
            organization_id=organization.id,
            account_type=account_type,
            currency=settings.functional_currency,
            display_name=display_name,
            holder_user_id=user.id,
            holder_name=display_name,
            per_transaction_limit=Decimal("100000.00"),
            daily_limit=Decimal("250000.00"),
        )

    alice = _ensure_account("", "Alice Checking", AccountType.CHECKING)
    bob = _ensure_account("", "Bob Wallet", AccountType.WALLET)
    merchant = _ensure_account("", "Demo Merchant", AccountType.MERCHANT)

    # Fund the demo accounts once, balanced against the cash vault.
    from ledgercore.modules.balances.models import CustomerBalance

    balance = session.get(CustomerBalance, alice.id)
    if balance is not None and balance.ledger_balance == 0:
        transactions.create_deposit(
            organization_id=organization.id,
            account_id=alice.id,
            amount=Decimal("10000.00"),
            currency=settings.functional_currency,
            description="Demo opening deposit",
        )
        transactions.create_deposit(
            organization_id=organization.id,
            account_id=bob.id,
            amount=Decimal("2500.00"),
            currency=settings.functional_currency,
            description="Demo opening deposit",
        )

    session.flush()
    logger.info(
        "bootstrap.demo_tenant",
        organization=organization.slug,
        user=user.email,
        accounts=[alice.account_number, bob.account_number, merchant.account_number],
    )
    _audit_bootstrap(session, settings, organization, user)
    return {
        "organization_id": str(organization.id),
        "organization_slug": organization.slug,
        "user_id": str(user.id),
        "email": user.email,
        "accounts": {
            "alice": alice.account_number,
            "bob": bob.account_number,
            "merchant": merchant.account_number,
        },
        "chart_codes": sorted(a.code for a in ledger.ensure_standard_chart(
            organization.id, settings.functional_currency
        ).values()),
    }




