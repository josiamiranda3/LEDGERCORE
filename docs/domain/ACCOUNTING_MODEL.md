# ACCOUNTING_MODEL

## The one rule

```
Σ debits = Σ credits
```

Every journal, in the transaction currency **and** in the functional currency.
It is enforced in three independent layers, so no single bug can violate it:

1. **Service** — `LedgerService.post_journal` computes the totals and refuses to
   persist an unbalanced journal.
2. **Database CHECK** — `status = 'POSTED' ⇒ total_debit = total_credit`.
3. **Deferred constraint trigger** — re-verifies the journal at `COMMIT`, which
   catches anything inserted outside the application.

## Debits and credits are not "in" and "out"

This is the single most common modelling error in fintech backends. A debit is
not universally "money leaving". The **account class** defines what a debit
means:

| Class | Normal side | A debit… | A credit… |
| --- | --- | --- | --- |
| ASSET | DEBIT | increases the asset | decreases the asset |
| LIABILITY | CREDIT | **decreases** what we owe | increases what we owe |
| EQUITY | CREDIT | decreases equity | increases equity |
| REVENUE | CREDIT | decreases revenue | increases revenue |
| EXPENSE | DEBIT | increases the expense | decreases the expense |

A customer deposit account is a **liability of the institution**: we owe the
customer their money. So crediting a customer account increases the balance the
customer can spend, and debiting it reduces it.

That is why the chart of accounts declares, for every account, both its class and
its derived natural side, and why `LedgerAccount.nature` is never guessed at
runtime.

## Chart of accounts

Provisioned per tenant in the functional currency, extended lazily per traded
currency for FX accounts.

| Code | Name | Class | Nature | Purpose |
| --- | --- | --- | --- | --- |
| 1000 | Cash & Settlement Assets | ASSET | DEBIT | Parent (non-postable) |
| 1010 | Settlement Account | ASSET | DEBIT | Where provider settlements land |
| 1020 | Clearing Account | ASSET | DEBIT | Value in flight to/from a provider |
| 1030 | Cash Vault | ASSET | DEBIT | Simulated cash position |
| 1050 | FX Position | ASSET | DEBIT | Inventory per currency |
| 2000 | Customer Liabilities | LIABILITY | CREDIT | Parent (non-postable) |
| 2010 | Customer Deposit Accounts | LIABILITY | CREDIT | Control account for deposits |
| 2020 | Customer Wallet Accounts | LIABILITY | CREDIT | Control account for wallets |
| 2030 | Merchant Payables | LIABILITY | CREDIT | Owed to merchants |
| 2040 | Reserved Funds | LIABILITY | CREDIT | Held for pending operations |
| 2090 | Suspense Account | LIABILITY | CREDIT | Unidentified incoming value |
| 3000 | Equity | EQUITY | CREDIT | Parent (non-postable) |
| 3010 | Retained Earnings | EQUITY | CREDIT | Accumulated results |
| 4000 | Revenue | REVENUE | CREDIT | Parent (non-postable) |
| 4010 | Fee Revenue | REVENUE | CREDIT | Fees charged to customers |
| 4020 | FX Spread Revenue | REVENUE | CREDIT | Spread earned on conversions |
| 4030 | Interest Revenue | REVENUE | CREDIT | Simulated interest |
| 5000 | Expenses | EXPENSE | DEBIT | Parent (non-postable) |
| 5010 | Provider Fees | EXPENSE | DEBIT | Costs charged by providers |
| 5020 | FX Gain / Loss | EXPENSE | DEBIT | Realised FX result |
| 5030 | Chargebacks & Losses | EXPENSE | DEBIT | Refunds and unrecoverable amounts |

Customer accounts additionally get their own leaf `LedgerAccount` whose `code`
is the customer account number.

## Posting a journal

```python
ledger.post_journal(
    organization_id=org_id,
    journal_type=JournalType.TRANSFER,
    currency="BRL",
    description="Transfer TX-…",
    lines=[
        JournalLine(ledger_account_id=source.id, direction=DEBIT,  amount=Decimal("100.00"), currency="BRL"),
        JournalLine(ledger_account_id=target.id, direction=CREDIT, amount=Decimal("100.00"), currency="BRL"),
    ],
)
```

`post_journal` performs, in order:

1. **Lock** every involved ledger account with `SELECT … FOR UPDATE`, ordered by
   id (deterministic order prevents deadlock cycles between opposite-direction
   transfers).
2. **Validate accounts** — active, postable, same tenant.
3. **Validate lines** — at least two, strictly positive amounts, one shared
   currency, precision within the currency exponent.
4. **Validate the equation** — `Σ debits = Σ credits`.
5. **Compute functional amounts** — with the supplied rate, or 1:1 for the
   functional currency, and re-verify balance.
6. **Allocate a gapless journal number** per organization
   (`INSERT … ON CONFLICT DO UPDATE … RETURNING`).
7. **Insert** the journal and its entries.
8. **Apply balance deltas** to the projection, rejecting an overdraft unless the
   account allows it.

## Worked example: a transfer of R$ 100,00

Alice (customer, liability) pays Bob (customer, liability).

```
DEBIT   2010/Alice   100.00     (liability ↓ — we owe Alice less)
CREDIT  2010/Bob     100.00     (liability ↑ — we owe Bob more)
```

Note that **no asset account moved**: the institution did not gain or lose
money, it changed *whom* it owes. A common (wrong) instinct is to model this as
debit-cash / credit-customer, which would break the balance sheet every time a
customer transfers internally.

## Worked example: a deposit of R$ 500,00

```
DEBIT   1030/Cash Vault      500.00   (asset ↑ — we now hold cash)
CREDIT  2010/Alice           500.00   (liability ↑ — we owe Alice more)
```

## Worked example: payment capture and settlement

Capture — the customer's debt to us is discharged into clearing:

```
DEBIT   2010/Alice     100.00   (liability ↓)
CREDIT  1020/Clearing  100.00   (asset ↑ — value in flight)
```

Settlement with a R$ 3,00 provider fee:

```
DEBIT   1010/Settlement   97.00   (asset ↑ — net cash received)
DEBIT   5010/ProviderFee   3.00   (expense ↑ — cost of the payment)
CREDIT  1020/Clearing    100.00   (asset ↓ — in-flight value resolved)
```

Three lines, still balanced, and the fee is recognised as an expense rather than
netting silently against revenue.

## Worked example: FX conversion BRL → USD

A single journal cannot span currencies (see
[MULTI_CURRENCY](MULTI_CURRENCY.md)), so a conversion posts **two** journals
linked to the same transaction:

```
Leg 1 (BRL):
DEBIT   2010/Alice          1000.00 BRL   (liability ↓)
CREDIT  1050/FX Position    1000.00 BRL   (BRL inventory ↑)

Leg 2 (USD):
DEBIT   1050/FX Position     184.50 USD   (USD inventory ↓)
CREDIT  2020/USD Account     184.50 USD   (liability ↑)
```

Each leg is independently balanced. The economic link is the shared
`metadata.quote_id` and `applied_rate`, preserving traceability of the original
amounts, the rate, its source and the moment of quotation.

## Reversals

A reversal never edits or deletes. It posts a **mirror** journal and links the
two:

```
original journal (POSTED)  ──reversed_by_journal_id──▶  reversal journal (REVERSAL)
            │                                                    │
        status → REVERSED                              reverses_journal_id ──▶ original
```

### Full reversal
Every entry's direction flips. The original moves to `REVERSED`.

### Partial reversal
Line amounts are capped per account at the requested amount. Because the cap is
applied to *every* line of the original, the mirror stays balanced by
construction. The original remains `POSTED` until the cumulative reversed amount
equals its total, at which point it becomes `REVERSED`.

Cumulative tracking lives on the transaction (`reversed_amount`,
`reversal_count`), which makes over-reversal impossible: a third partial reversal
beyond the remaining amount is rejected.

### What is forbidden
* Reversing a non-posted journal.
* Reversing an already fully reversed journal.
* Reversing a reversal.
* `UPDATE`/`DELETE` on a posted journal or entry — blocked by PostgreSQL.

## Statements

`GET /accounts/{id}/statement` derives everything from journal entries:

* **Opening balance**: net movement strictly before the window. When no lower
  bound is supplied the window starts at the beginning of time, so the opening
  balance is zero — otherwise entries would be counted twice.
* **Running balance**: sign follows the account's normal side.
* **Closing balance**: must equal the account's ledger balance when the window
  covers all history. This is asserted in the test suite.

## Financial closing

Period close is expressed as a reporting query over a date range
(`journal_entries.created_at`) rather than a destructive month-end operation.
This keeps history immutable and makes restatements a matter of re-running a
report, not rewriting the ledger. A dedicated `CLOSING` journal type exists for
explicit closing entries if an operator needs to post one.

## Integrity auditing

Three independent checks, all exposed through the API and the CLI:

| Check | Endpoint | What it proves |
| --- | --- | --- |
| Accounting equation | `GET /ledger/integrity` | No posted journal is unbalanced (both currencies), every journal has ≥ 2 entries, no impossible balance row |
| Projection vs ledger | `GET /admin/integrity/balances` | Every customer balance equals the value recomputed from entries |
| Audit chain | `GET /audit/verify` | No audit record was modified or removed |

```bash
python -m ledgercore.cli check
```

## Related

* [ADR-002 Double-entry accounting](../adr/ADR-002-double-entry.md)
* [ADR-009 Immutable ledger](../adr/ADR-009-immutable-ledger.md)
* [ADR-010 Balance projection](../adr/ADR-010-balance-projection.md)
