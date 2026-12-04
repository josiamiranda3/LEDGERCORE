# MULTI_CURRENCY

## Precision first

Every currency declares an **exponent**: the number of decimal places it
supports. That exponent is the single authority for the scale of any amount.

| Currency | Exponent | Example valid | Example rejected |
| --- | --- | --- | --- |
| BRL, USD, EUR | 2 | `1234.56` | `1234.567` |
| JPY, KRW, CLP | 0 | `1234` | `1234.5` |
| KWD, BHD, JOD | 3 | `1.234` | `1.2345` |
| BTC | 8 | `0.00000001` | `0.000000001` |

An amount carrying more precision than the currency allows is **rejected**, not
silently rounded. Rounding only happens when a caller explicitly asks for it
(`Money.quantized(policy)` / `quantize(amount, currency, policy)`), with a named
policy:

* `HALF_UP` — default for presentation (0.005 → 0.01)
* `HALF_EVEN` — banker's rounding for statistical aggregates
* `DOWN` — truncation, used where under-charging is the safe direction

Storage uses `NUMERIC(38, 12)` — generous enough for every ISO currency plus
crypto-like assets, while the application keeps the per-currency exponent tight.
Rates use `NUMERIC(38, 18)`.

## Functional currency

Consolidated reporting is denominated in a **functional currency**, `BRL` by
default and configurable per environment and per organization. Every journal
entry stores both:

* `amount` in the transaction currency,
* `functional_amount` in the functional currency,
* `exchange_rate` applied to produce it.

A balanced journal must therefore also be balanced in the functional currency.
That second check is what makes consolidated reports reconciliable with their
source records rather than approximately right.

## Never sum across currencies

```python
Money(Decimal("10.00"), "BRL") + Money(Decimal("10.00"), "USD")
# CurrencyMismatchError: cross-currency arithmetic requires an explicit conversion
```

Aggregates are always grouped by currency. The reports API takes a `currency`
parameter for the same reason: there is no such thing as a total across
currencies without a conversion date and rate.

## Exchange rates

`exchange_rates` is **append-only**. A new quotation inserts a new row; it never
overwrites an old one. That is what allows a conversion made six months ago to
still report the rate that was actually applied.

Each rate records:

| Field | Meaning |
| --- | --- |
| `base_currency` / `quote_currency` | 1 unit of base = `rate` units of quote |
| `rate` / `inverse_rate` | The quotation and its inverse |
| `bid` / `ask` / `spread_bps` | Dealer pricing where available |
| `source_id` | Which feed produced it (`manual`, `simulator`, `central_bank`) |
| `quoted_at` / `valid_from` / `valid_until` | When it was quoted and how long it applies |

### Resolution order

1. **Direct** pair (`USD → BRL`).
2. **Inverse** pair (`BRL → USD`), inverted.
3. **Triangulation** through the functional currency (`EUR → BRL → JPY`), when
   both legs exist. The synthetic rate records both leg ids in its metadata so
   the derivation stays auditable.

If none applies, the request fails with `404 no exchange rate available for
PAIR at INSTANT`. The system never invents a rate.

## Quotes

`POST /exchange/quotes` freezes everything that could move between the customer
seeing a price and accepting it:

| Frozen field | Why it matters |
| --- | --- |
| `applied_rate` | The rate, including spread, is locked |
| `spread_bps` | The commercial margin is recorded |
| `source_amount` / `target_amount` | Both sides are fixed |
| `fee_amount` / `fee_currency` | The fee is priced into the quote |
| `rounding_policy` | The scale rule is explicit |
| `expires_at` | The quote dies on schedule |

Quoting twice with the same input can produce different numbers if the market
moved — that is correct behaviour, and the stored quote proves which was shown.

### Spread mechanics

```
customer_rate = market_rate × (1 − spread_bps / 10 000)
target        = quantize(source_amount × customer_rate, target_currency)
fee           = quantize(target × fee_rate, target_currency)
net_target    = target − fee
```

A positive spread always works **against** the customer: that is the revenue.

## Conversion execution

`POST /exchange/conversions` consumes a quote and posts two single-currency
journals (see [ACCOUNTING_MODEL](ACCOUNTING_MODEL.md#worked-example-fx-conversion-brl--usd)).

A conversion is traceable end to end:

| Recorded | Where |
| --- | --- |
| Original amount and currency | `transactions.amount`, `transactions.currency` |
| Target amount and currency | `transactions.destination_amount`, `destination_currency` |
| Applied rate | `transactions.exchange_rate`, `exchange_quotes.applied_rate`, entry `exchange_rate` |
| Rate source | `exchange_rates.source_id` |
| Quotation moment | `exchange_rates.quoted_at` |
| Rounding policy | `exchange_quotes.rounding_policy` |
| Functional values | every `journal_entries.functional_amount` |
| Journal linkage | both journals share `reference_id` = transaction id |

## Position accounting

Each traded currency gets its own `1050 FX Position` account, provisioned lazily.
The position is an ASSET: holding foreign currency is inventory we own.

```
Conversion BRL → USD of BRL 1 000 at 5.42:

BRL leg:  DEBIT customer(BRL) 1 000.00 / CREDIT position(BRL) 1 000.00
USD leg:  DEBIT position(USD)   184.50 / CREDIT customer(USD)   184.50
```

Balances per currency remain internally consistent, and the pair of legs
preserves the economic relationship.

### FX gain and loss

Realised results are booked to `5020 FX Gain / Loss` (expense, allows negative)
against `4020 FX Spread Revenue` when a spread is earned. Unrealised revaluation
is **not** implemented — that would require a period-end revaluation job and a
defined accounting policy, neither of which is claimed here.

## Currency metadata lifecycle

`GET /currencies` exposes code, exponent, symbol, activity flag and whether the
currency is the functional one. A currency that is absent from the table is
rejected by the database foreign keys on every monetary table — you cannot
accidentally post in an unregistered currency.

## Related

* [ADR-004 Decimal money](../adr/ADR-004-decimal-money.md)
* [ADR-006 Multi-currency accounting](../adr/ADR-006-multi-currency.md)
* [ACCOUNTING_MODEL](ACCOUNTING_MODEL.md)
