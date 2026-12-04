"""Standard chart of accounts.

Codes follow a compact convention:
``1xxx`` assets, ``2xxx`` liabilities, ``3xxx`` equity, ``4xxx`` revenue,
``5xxx`` expenses.

A customer deposit account is a **liability** of the institution: the customer
is owed the money. Debiting that account (normal side CREDIT) reduces what the
institution owes. This is why "debit" is never treated as "money out".
"""

from __future__ import annotations

from dataclasses import dataclass

from ledgercore.modules.ledger.models import AccountClass, AccountNature


@dataclass(frozen=True, slots=True)
class ChartSpec:
    code: str
    name: str
    account_class: AccountClass
    nature: AccountNature
    description: str
    purpose: str
    is_postable: bool = True
    allows_negative: bool = False
    allows_overdraft: bool = False


def _spec(
    code: str,
    name: str,
    account_class: AccountClass,
    description: str,
    purpose: str,
    *,
    is_postable: bool = True,
    allows_negative: bool = False,
    allows_overdraft: bool = False,
) -> ChartSpec:
    nature = (
        AccountNature.DEBIT
        if account_class in (AccountClass.ASSET, AccountClass.EXPENSE)
        else AccountNature.CREDIT
    )
    return ChartSpec(
        code=code,
        name=name,
        account_class=account_class,
        nature=nature,
        description=description,
        purpose=purpose,
        is_postable=is_postable,
        allows_negative=allows_negative,
        allows_overdraft=allows_overdraft,
    )


STANDARD_CHART: tuple[ChartSpec, ...] = (
    # ------------------------------------------------------------- assets
    _spec("1000", "Cash & Settlement Assets", AccountClass.ASSET, "Parent roll-up", "CASH_PARENT", is_postable=False),
    _spec("1010", "Settlement Account", AccountClass.ASSET, "Provider settlement holding account", "SETTLEMENT", allows_negative=True),
    _spec("1020", "Clearing Account", AccountClass.ASSET, "In-flight clearing between legs", "CLEARING", allows_negative=True),
    _spec("1030", "Cash Vault", AccountClass.ASSET, "Simulated cash position", "CASH", allows_negative=True),
    _spec("1050", "FX Position", AccountClass.ASSET, "Inventory position per currency", "FX_POSITION", allows_negative=True),
    # --------------------------------------------------------- liabilities
    _spec("2000", "Customer Liabilities", AccountClass.LIABILITY, "Parent roll-up", "CUSTOMER_PARENT", is_postable=False),
    _spec("2010", "Customer Deposit Accounts", AccountClass.LIABILITY, "Control account for customer deposits", "CUSTOMER_DEPOSIT"),
    _spec("2020", "Customer Wallet Accounts", AccountClass.LIABILITY, "Control account for digital wallets", "CUSTOMER_WALLET"),
    _spec("2030", "Merchant Payables", AccountClass.LIABILITY, "Balances owed to merchants", "MERCHANT_PAYABLE"),
    _spec("2040", "Reserved Funds", AccountClass.LIABILITY, "Funds reserved for pending operations", "RESERVED_FUNDS", allows_negative=True),
    _spec("2090", "Suspense Account", AccountClass.LIABILITY, "Unidentified incoming value", "SUSPENSE", allows_negative=True),
    # --------------------------------------------------------------- equity
    _spec("3000", "Equity", AccountClass.EQUITY, "Capital and retained earnings", "EQUITY", is_postable=False),
    _spec("3010", "Retained Earnings", AccountClass.EQUITY, "Accumulated results", "RETAINED_EARNINGS"),
    # -------------------------------------------------------------- revenue
    _spec("4000", "Revenue", AccountClass.REVENUE, "Parent roll-up", "REVENUE_PARENT", is_postable=False),
    _spec("4010", "Fee Revenue", AccountClass.REVENUE, "Fees charged to customers", "FEE_REVENUE"),
    _spec("4020", "FX Spread Revenue", AccountClass.REVENUE, "Spread earned on conversions", "FX_SPREAD_REVENUE"),
    _spec("4030", "Interest Revenue", AccountClass.REVENUE, "Simulated interest income", "INTEREST_REVENUE"),
    # -------------------------------------------------------------- expense
    _spec("5000", "Expenses", AccountClass.EXPENSE, "Parent roll-up", "EXPENSE_PARENT", is_postable=False),
    _spec("5010", "Provider Fees", AccountClass.EXPENSE, "Costs charged by payment providers", "PROVIDER_FEES"),
    _spec("5020", "FX Gain / Loss", AccountClass.EXPENSE, "Realised FX result", "FX_GAIN_LOSS", allows_negative=True),
    _spec("5030", "Chargebacks & Losses", AccountClass.EXPENSE, "Refunds and unrecoverable amounts", "CHARGEBACKS"),
)
