"""Exact monetary arithmetic.

Rules enforced here (see ADR-004):

* Money is never represented with binary floating point. The only numeric
  types allowed are :class:`decimal.Decimal` and ``int`` minor units.
* Every currency declares an exponent (ISO 4217 minor units). The exponent is
  the single source of truth for the allowed scale of a currency.
* An amount whose scale exceeds the currency exponent is *rejected* rather
  than silently rounded, unless the caller explicitly asks for rounding via
  :func:`quantize` / :meth:`Money.quantized`.
* Adding or comparing different currencies raises :class:`CurrencyMismatchError`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
    localcontext,
)
from typing import Final

__all__ = [
    "CURRENCY_EXPONENTS",
    "CurrencyMismatchError",
    "InvalidAmountError",
    "Money",
    "RoundingPolicy",
    "currency_exponent",
    "from_minor_units",
    "normalize_currency",
    "quantize",
    "to_minor_units",
]

_CURRENCY_RE: Final = re.compile(r"^[A-Z]{3}$")

#: ISO-4217 exponent (number of decimal places) per currency.
#: Currencies absent from this table default to 2 decimal places.
CURRENCY_EXPONENTS: Final[dict[str, int]] = {
    "BRL": 2,
    "USD": 2,
    "EUR": 2,
    "GBP": 2,
    "CHF": 2,
    "CAD": 2,
    "AUD": 2,
    "JPY": 0,
    "KRW": 0,
    "CLP": 0,
    "PYG": 0,
    "ISK": 0,
    "VND": 0,
    "XAF": 0,
    "XOF": 0,
    "XPF": 0,
    "UGX": 0,
    "RWF": 0,
    "KWD": 3,
    "BHD": 3,
    "JOD": 3,
    "OMR": 3,
    "TND": 3,
    "LYD": 3,
    "IQD": 3,
    "BTC": 8,
    "ETH": 18,
}

DEFAULT_EXPONENT: Final = 2

RoundingPolicy = str  # literal-ish alias for readability in signatures

_ROUNDING_MODES = {
    "HALF_UP": ROUND_HALF_UP,
    "HALF_EVEN": ROUND_HALF_EVEN,
    "DOWN": ROUND_DOWN,
}


class InvalidAmountError(ValueError):
    """Raised when an amount cannot be interpreted as exact money."""


class CurrencyMismatchError(ValueError):
    """Raised when two monetary values in different currencies are combined."""


def normalize_currency(code: str) -> str:
    """Uppercase and validate an ISO-4217 style alphabetic code."""
    if not isinstance(code, str):
        raise InvalidAmountError(f"currency must be a string, got {type(code).__name__}")
    normalized = code.strip().upper()
    if not _CURRENCY_RE.match(normalized):
        raise InvalidAmountError(f"invalid currency code: {code!r}")
    return normalized


def currency_exponent(code: str) -> int:
    """Decimal places used by ``code``."""
    return CURRENCY_EXPONENTS.get(normalize_currency(code), DEFAULT_EXPONENT)


def _rounding_mode(policy: RoundingPolicy) -> str:
    try:
        return _ROUNDING_MODES[policy]
    except KeyError as exc:  # pragma: no cover - guarded by config enum
        raise InvalidAmountError(f"unsupported rounding policy: {policy}") from exc


def _quantum(exponent: int) -> Decimal:
    if exponent == 0:
        return Decimal("1")
    return Decimal(1).scaleb(-exponent)


def quantize(amount: Decimal, currency: str, policy: RoundingPolicy = "HALF_UP") -> Decimal:
    """Round ``amount`` to the currency scale using ``policy``."""
    exponent = currency_exponent(currency)
    with localcontext() as ctx:
        ctx.prec = max(34, len(amount.as_tuple().digits) + 6)
        try:
            return amount.quantize(_quantum(exponent), rounding=_rounding_mode(policy))
        except InvalidOperation as exc:
            raise InvalidAmountError(f"cannot quantize {amount} to {currency} scale") from exc


def to_minor_units(amount: Decimal, currency: str) -> int:
    """Convert an exact amount to integer minor units.

    Raises if the amount carries more precision than the currency allows: the
    conversion must never round implicitly.
    """
    exponent = currency_exponent(currency)
    if amount != amount.to_integral_value() and exponent == 0:
        raise InvalidAmountError(f"{amount} is not a whole number of {currency} minor units")
    scaled = amount.scaleb(exponent)
    if scaled != scaled.to_integral_value():
        raise InvalidAmountError(
            f"{amount} has more precision than {currency} supports ({exponent} decimals)"
        )
    return int(scaled.to_integral_value())


def from_minor_units(minor: int, currency: str) -> Decimal:
    """Convert integer minor units into an exact decimal amount."""
    if not isinstance(minor, int) or isinstance(minor, bool):
        raise InvalidAmountError("minor units must be an integer")
    return Decimal(minor).scaleb(-currency_exponent(currency))


@dataclass(frozen=True, slots=True, order=False)
class Money:
    """An immutable exact amount in a single currency."""

    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "currency", normalize_currency(self.currency))
        if isinstance(self.amount, float):
            raise InvalidAmountError("float is forbidden for monetary amounts")
        if isinstance(self.amount, int):
            object.__setattr__(self, "amount", Decimal(self.amount))
        elif not isinstance(self.amount, Decimal):
            raise InvalidAmountError(f"unsupported amount type: {type(self.amount).__name__}")
        if not self.amount.is_finite():
            raise InvalidAmountError("monetary amounts must be finite")
        exponent = currency_exponent(self.currency)
        if self.amount != quantize(self.amount, self.currency):
            raise InvalidAmountError(
                f"{self.amount} exceeds the {exponent}-decimal precision of {self.currency}"
            )

    # ------------------------------------------------------------- builders
    @classmethod
    def zero(cls, currency: str) -> Money:
        return cls(Decimal(0).quantize(_quantum(currency_exponent(currency))), currency)

    @classmethod
    def from_minor(cls, minor: int, currency: str) -> Money:
        return cls(from_minor_units(minor, currency), currency)

    @classmethod
    def parse(cls, value: str | int | Decimal, currency: str) -> Money:
        parsed: Decimal
        if isinstance(value, str):
            try:
                parsed = Decimal(value.strip())
            except InvalidOperation as exc:
                raise InvalidAmountError(f"invalid decimal string: {value!r}") from exc
        elif isinstance(value, int):
            parsed = Decimal(value)
        else:
            parsed = value
        return cls(parsed, currency)

    # -------------------------------------------------------------- helpers
    @property
    def exponent(self) -> int:
        return currency_exponent(self.currency)

    def minor_units(self) -> int:
        return to_minor_units(self.amount, self.currency)

    def is_zero(self) -> bool:
        return self.amount == 0

    def is_positive(self) -> bool:
        return self.amount > 0

    def is_negative(self) -> bool:
        return self.amount < 0

    def quantized(self, policy: RoundingPolicy = "HALF_UP") -> Money:
        return Money(quantize(self.amount, self.currency, policy), self.currency)

    def as_str(self) -> str:
        """Canonical fixed-scale string representation (for logs and APIs)."""
        return f"{quantize(self.amount, self.currency):f}"

    # ----------------------------------------------------------- operations
    def _same_currency(self, other: Money) -> None:
        if not isinstance(other, Money):
            raise InvalidAmountError(f"expected Money, got {type(other).__name__}")
        if other.currency != self.currency:
            raise CurrencyMismatchError(
                f"cannot combine {self.currency} with {other.currency}: cross-currency "
                "arithmetic requires an explicit conversion"
            )

    def __add__(self, other: Money) -> Money:
        self._same_currency(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._same_currency(other)
        return Money(self.amount - other.amount, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.amount, self.currency)

    def __abs__(self) -> Money:
        return Money(abs(self.amount), self.currency)

    def __mul__(self, factor: Decimal | int) -> Money:
        if isinstance(factor, float):
            raise InvalidAmountError("float multipliers are forbidden")
        if isinstance(factor, int):
            factor = Decimal(factor)
        if not isinstance(factor, Decimal):
            raise InvalidAmountError("multiplier must be Decimal or int")
        return Money(self.amount * factor, self.currency)

    def multiply_rounded(self, factor: Decimal | int, policy: RoundingPolicy = "HALF_UP") -> Money:
        """Multiply and immediately round to the currency scale."""
        if isinstance(factor, int):
            factor = Decimal(factor)
        return Money(quantize(self.amount * factor, self.currency, policy), self.currency)

    def __lt__(self, other: Money) -> bool:
        self._same_currency(other)
        return self.amount < other.amount

    def __le__(self, other: Money) -> bool:
        self._same_currency(other)
        return self.amount <= other.amount

    def __gt__(self, other: Money) -> bool:
        self._same_currency(other)
        return self.amount > other.amount

    def __ge__(self, other: Money) -> bool:
        self._same_currency(other)
        return self.amount >= other.amount

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        return self.currency == other.currency and self.amount == other.amount

    def __hash__(self) -> int:
        return hash((self.currency, self.amount))

    def __str__(self) -> str:
        return f"{self.as_str()} {self.currency}"

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"Money({self.as_str()!r}, {self.currency!r})"


def sum_money(values: list[Money], currency: str | None = None) -> Money:
    """Sum a list of same-currency amounts without precision loss."""
    if not values:
        return Money.zero(currency or "BRL")
    target = currency or values[0].currency
    total = Money.zero(target)
    for value in values:
        total = total + value
    return total

