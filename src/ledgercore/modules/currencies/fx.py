"""Foreign-exchange conversion execution.

Accounting for a conversion from currency A to currency B (both the customer
side and the FX position side are booked, so the books stay balanced per
currency):

```
DEBIT  customer_A          (A)  value leaves the source wallet
CREDIT fx_position_A       (A)  position in A increases (asset, contra)

DEBIT  fx_position_B       (B)  position in B decreases
CREDIT customer_B          (B)  value arrives in the destination wallet

DEBIT  fx_gain_loss        (B)  spread/fee cost recognised
CREDIT fx_spread_revenue   (B)  revenue recognised
```

Because each journal is single-currency, the accounting equation holds inside
it; the multi-currency nature is represented by the *pair* of journals linked
to the same FX transaction.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.accounts.models import AccountStatus
from ledgercore.modules.balances.service import BalanceService
from ledgercore.modules.currencies.service import CurrencyService
from ledgercore.modules.ledger.models import EntryDirection, JournalType
from ledgercore.modules.ledger.service import JournalLine, LedgerService
from ledgercore.modules.transactions.models import TransactionStatus, TransactionType
from ledgercore.modules.transactions.service import TransactionService
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import NotFoundError, ValidationError
from ledgercore.shared.money import Money, quantize


@dataclass(slots=True)
class ConversionResult:
    transaction_id: uuid.UUID
    reference: str
    quote_id: uuid.UUID
    source_amount: Decimal
    source_currency: str
    target_amount: Decimal
    target_currency: str
    applied_rate: Decimal
    spread_bps: int
    fee_amount: Decimal
    journal_ids: list[uuid.UUID]


class FXService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.ledger = LedgerService(session, self.settings)
        self.balances = BalanceService(session, self.settings)
        self.currency = CurrencyService(session, self.settings)
        self.transactions = TransactionService(session, self.settings)

    def _system(self, organization_id: uuid.UUID, code: str, currency: str):
        account = self.ledger.get_account_by_code(organization_id, code, currency)
        if account is None:
            account = self._ensure_currency_system_account(organization_id, code, currency)
        return account

    def _ensure_currency_system_account(
        self, organization_id: uuid.UUID, code: str, currency: str
    ):
        """Provision a per-currency system account on first use.

        The standard chart is created in the functional currency only. An FX
        position (and fee/expense) account is needed for every traded currency;
        creating it lazily keeps the chart complete without pre-creating
        accounts for currencies the tenant never touches.
        """
        from ledgercore.modules.ledger.chart import STANDARD_CHART
        from ledgercore.modules.ledger.models import LedgerAccount, LedgerAccountStatus

        spec = next((s for s in STANDARD_CHART if s.code == code), None)
        if spec is None:
            raise NotFoundError(f"unknown system ledger account code {code}")
        account = LedgerAccount(
            organization_id=organization_id,
            code=code,
            name=f"{spec.name} ({currency})",
            description=f"{spec.description} — provisioned for {currency}",
            account_class=spec.account_class.value,
            nature=spec.nature.value,
            currency=currency,
            status=LedgerAccountStatus.ACTIVE.value,
            is_postable=True,
            is_system=True,
            allows_negative=spec.allows_negative,
            allows_overdraft=spec.allows_overdraft,
            purpose=spec.purpose,
        )
        self.session.add(account)
        self.session.flush()
        return account

    def convert(
        self,
        *,
        organization_id: uuid.UUID,
        quote_id: uuid.UUID,
        source_account_id: uuid.UUID,
        target_account_id: uuid.UUID,
        actor_id: uuid.UUID | None = None,
        correlation_id: str | None = None,
        description: str | None = None,
    ) -> ConversionResult:
        quote = self.currency.get_quote(quote_id, organization_id)
        source = self.transactions.get_account(source_account_id, organization_id)
        target = self.transactions.get_account(target_account_id, organization_id)

        if source.currency != quote.source_currency:
            raise ValidationError(
                "source account currency does not match the quote",
                code="quote_source_mismatch",
                details={"account": source.currency, "quote": quote.source_currency},
            )
        if target.currency != quote.target_currency:
            raise ValidationError(
                "target account currency does not match the quote",
                code="quote_target_mismatch",
                details={"account": target.currency, "quote": quote.target_currency},
            )
        if source.status != AccountStatus.ACTIVE.value or target.status != AccountStatus.ACTIVE.value:
            raise ValidationError(
                "both accounts must be active for a conversion", code="account_not_operable"
            )
        if quote.status != "ACTIVE":
            raise ValidationError(
                f"quote is not usable ({quote.status})", code="quote_not_usable"
            )

        source_amount = Decimal(quote.source_amount)
        target_amount = Decimal(quote.target_amount)
        source_money = Money(source_amount, quote.source_currency)
        target_money = Money(target_amount, quote.target_currency)

        tx = self.transactions.build_transaction(
            organization_id=organization_id,
            transaction_type=TransactionType.FX_CONVERSION,
            amount=source_money,
            source_account_id=source.id,
            destination_account_id=target.id,
            description=description or "Currency conversion",
            created_by=actor_id,
            correlation_id=correlation_id,
            functional_amount=source_money,
            exchange_rate=Decimal(quote.applied_rate),
            destination_amount=target_money,
            fee_amount=Money(Decimal(quote.fee_amount), quote.target_currency),
        )
        self.transactions.transition(
            tx, TransactionStatus.PROCESSING, event_type="transaction.processing", actor_id=actor_id
        )

        source_ledger = self.ledger.get_account(source.ledger_account_id)  # type: ignore[arg-type]
        target_ledger = self.ledger.get_account(target.ledger_account_id)  # type: ignore[arg-type]
        position_source = self._system(organization_id, "1050", quote.source_currency)
        position_target = self._system(organization_id, "1050", quote.target_currency)

        # Leg 1: customer pays in the source currency, position absorbs it.
        leg1 = self.ledger.post_journal(
            organization_id=organization_id,
            journal_type=JournalType.FX_CONVERSION,
            currency=quote.source_currency,
            description=f"FX conversion {tx.reference} — source leg",
            lines=[
                JournalLine(
                    ledger_account_id=source_ledger.id,
                    direction=EntryDirection.DEBIT,
                    amount=source_amount,
                    currency=quote.source_currency,
                    description="Conversion source",
                ),
                JournalLine(
                    ledger_account_id=position_source.id,
                    direction=EntryDirection.CREDIT,
                    amount=source_amount,
                    currency=quote.source_currency,
                    description="FX position in source currency",
                ),
            ],
            reference_type="fx_conversion",
            reference_id=tx.id,
            correlation_id=correlation_id,
            posted_by=actor_id,
            metadata={"quote_id": str(quote.id), "applied_rate": str(quote.applied_rate)},
        )

        # Leg 2: position releases the target currency to the customer.
        leg2 = self.ledger.post_journal(
            organization_id=organization_id,
            journal_type=JournalType.FX_CONVERSION,
            currency=quote.target_currency,
            description=f"FX conversion {tx.reference} — target leg",
            lines=[
                JournalLine(
                    ledger_account_id=position_target.id,
                    direction=EntryDirection.DEBIT,
                    amount=target_amount,
                    currency=quote.target_currency,
                    description="FX position in target currency",
                ),
                JournalLine(
                    ledger_account_id=target_ledger.id,
                    direction=EntryDirection.CREDIT,
                    amount=target_amount,
                    currency=quote.target_currency,
                    description="Conversion target",
                ),
            ],
            reference_type="fx_conversion",
            reference_id=tx.id,
            correlation_id=correlation_id,
            posted_by=actor_id,
            metadata={"quote_id": str(quote.id), "applied_rate": str(quote.applied_rate)},
        )

        journal_ids = [leg1.journal.id, leg2.journal.id]

        # Leg 3: recognise the conversion fee as revenue (if any).
        fee_amount = Decimal(quote.fee_amount)
        if fee_amount > 0:
            revenue = self._system(organization_id, "4010", quote.target_currency)
            expense = self._system(organization_id, "5020", quote.target_currency)
            fee_journal = self.ledger.post_journal(
                organization_id=organization_id,
                journal_type=JournalType.FEE,
                currency=quote.target_currency,
                description=f"FX fee {tx.reference}",
                lines=[
                    JournalLine(
                        ledger_account_id=expense.id,
                        direction=EntryDirection.DEBIT,
                        amount=quantize(fee_amount, quote.target_currency),
                        currency=quote.target_currency,
                        description="FX cost recognition",
                    ),
                    JournalLine(
                        ledger_account_id=revenue.id,
                        direction=EntryDirection.CREDIT,
                        amount=quantize(fee_amount, quote.target_currency),
                        currency=quote.target_currency,
                        description="FX fee revenue",
                    ),
                ],
                reference_type="fx_conversion",
                reference_id=tx.id,
                correlation_id=correlation_id,
                posted_by=actor_id,
            )
            journal_ids.append(fee_journal.journal.id)

        tx.journal_id = leg1.journal.id
        self.balances.apply(
            source,
            ledger_delta=-source_amount,
            change_type="FX_CONVERSION_OUT",
            reference_type="transaction",
            reference_id=tx.id,
            journal_id=leg1.journal.id,
            description=description,
        )
        self.balances.apply(
            target,
            ledger_delta=target_amount,
            change_type="FX_CONVERSION_IN",
            reference_type="transaction",
            reference_id=tx.id,
            journal_id=leg2.journal.id,
            description=description,
        )

        self.currency.consume_quote(quote, tx.id)
        self.transactions.transition(
            tx,
            TransactionStatus.COMPLETED,
            event_type="transaction.completed",
            payload={"journal_ids": [str(j) for j in journal_ids], "quote_id": str(quote.id)},
        )
        enqueue_event(
            self.session,
            event_type=EventType.FX_CONVERSION_COMPLETED,
            aggregate_type="transaction",
            aggregate_id=tx.id,
            organization_id=organization_id,
            payload={
                "transaction_id": tx.id,
                "quote_id": quote.id,
                "source_currency": quote.source_currency,
                "source_amount": str(quote.source_amount),
                "target_currency": quote.target_currency,
                "target_amount": str(quote.target_amount),
                "applied_rate": str(quote.applied_rate),
                "spread_bps": quote.spread_bps,
                "fee_amount": str(quote.fee_amount),
                "journal_ids": [str(j) for j in journal_ids],
            },
            settings=self.settings,
        )
        self.session.flush()
        return ConversionResult(
            transaction_id=tx.id,
            reference=tx.reference,
            quote_id=quote.id,
            source_amount=source_amount,
            source_currency=quote.source_currency,
            target_amount=target_amount,
            target_currency=quote.target_currency,
            applied_rate=Decimal(quote.applied_rate),
            spread_bps=quote.spread_bps,
            fee_amount=fee_amount,
            journal_ids=journal_ids,
        )
