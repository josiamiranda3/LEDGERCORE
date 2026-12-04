# ADR-004 — Decimal Monetary Representation

**Status:** Accepted
**Date:** 2026-12-03
**Deciders:** Financial Systems Engineer, Principal Architect, QA Engineer

## Context

Binary floating point cannot represent most decimal fractions exactly:

```python
>>> 0.1 + 0.2
0.30000000000000004
>>> 10.10 * 3
30.299999999999997
```

In a ledger, a fraction of a cent per operation compounds into a real imbalance,
and `Σ debits = Σ credits` fails for reasons that are invisible in code review.

## Decision

**Monetary amounts are `Decimal` in Python and `NUMERIC` in PostgreSQL. A float
never touches the money path.**

### Rules

1. `Money` is an immutable value object: `Decimal` amount + ISO-4217 currency.
2. Constructing `Money` from a `float` raises `InvalidAmountError`.
3. Every currency declares an **exponent** (its allowed number of decimals).
   An amount with more precision is **rejected**, never silently rounded.
4. Rounding happens only when explicitly requested, with a named policy:
   `HALF_UP` (default), `HALF_EVEN`, `DOWN`.
5. Cross-currency arithmetic raises `CurrencyMismatchError` — never converts
   implicitly.
6. Storage is `NUMERIC(38, 12)` for amounts and `NUMERIC(38, 18)` for rates.
7. At the API boundary, JSON numbers are coerced to `Decimal` immediately, and
   responses serialize amounts as **strings**.

### Currency exponents

| Exponent | Currencies |
| --- | --- |
| 0 | JPY, KRW, CLP, ISK, VND, XOF |
| 2 | BRL, USD, EUR, GBP, CHF, CAD, AUD |
| 3 | KWD, BHD, JOD, OMR, TND |
| 8 | BTC |

## Consequences

**Positive**

* Arithmetic is exact and reproducible on any machine.
* `0.1 + 0.2 == 0.3` holds — the ledger balances for arithmetic reasons, not by
  luck.
* Currency-specific precision is enforced, so a JPY amount can never carry
  fractional yen.
* String serialization means no client can reintroduce float error.

**Negative**

* Slightly more verbose call sites (`Decimal("10.50")`, not `10.50`).
* Developers must know the exponent rule; the type system catches it at the
  boundary with a clear error.
* JSON consumers must parse strings rather than numbers.

**Neutral**

* `NUMERIC(38,12)` is generous enough for any ISO currency and crypto-like
  assets, while the application keeps per-currency scale tight.

## Enforcement points

| Layer | Mechanism |
| --- | --- |
| Domain | `Money.__post_init__` rejects float, NaN, infinity, excess precision |
| Service | `quantize()` before any journal line is posted |
| Database | `NUMERIC` columns; `amount > 0` checks |
| API input | `field_validator(mode="before")` converts numbers to `Decimal` |
| API output | `field_serializer` emits fixed-scale strings |
| Tests | 60 unit tests in `tests/unit/test_money.py` |

## Worked proof

```python
Money(Decimal("0.10"), "BRL") + Money(Decimal("0.20"), "BRL")
# Money('0.30', 'BRL')                       exact

Money(0.1 + 0.2, "BRL")
# InvalidAmountError: float is forbidden for monetary amounts

Money(Decimal("10.555"), "BRL")
# InvalidAmountError: exceeds the 2-decimal precision of BRL

Money(Decimal("1.234"), "KWD")               # valid — KWD has 3 decimals
Money(Decimal("10.00"), "BRL") + Money(Decimal("10.00"), "USD")
# CurrencyMismatchError
```

## Alternatives considered

| Alternative | Rejected because |
| --- | --- |
| `float` / `double` | Cannot represent decimal fractions; compounds into imbalance |
| Integer minor units only | Works for simple cases, but breaks down with 0-, 3- and 8-decimal currencies and with FX rates; still needs a scale authority |
| `Decimal` with global context precision | Global mutable context is a hidden dependency; explicit per-currency quantize is predictable |
| Strings everywhere | Exact, but pushes arithmetic mistakes to call sites and invites ad-hoc parsing |

The chosen approach — `Decimal` plus an explicit per-currency exponent plus
rejection of excess precision — keeps exactness and makes the scale rule
auditable.

## Compliance

* `src/ledgercore/shared/money/__init__.py` — the only arithmetic primitive.
* `tests/unit/test_money.py` — 60 tests covering construction, precision,
  rounding policies, minor units, ordering and cross-currency rejection.
* `tests/unit/test_security_schemas.py` — asserts float coercion and string
  serialization at the API boundary.
