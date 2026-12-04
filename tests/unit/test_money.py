"""Unit tests for exact monetary arithmetic (no database)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from ledgercore.shared.money import (
    CURRENCY_EXPONENTS,
    CurrencyMismatchError,
    InvalidAmountError,
    Money,
    currency_exponent,
    from_minor_units,
    normalize_currency,
    quantize,
    to_minor_units,
)


class TestCurrencyMetadata:
    @pytest.mark.parametrize(
        ("code", "expected"),
        [("BRL", 2), ("USD", 2), ("JPY", 0), ("KWD", 3), ("BTC", 8), ("XYZ", 2)],
    )
    def test_exponent(self, code: str, expected: int) -> None:
        assert currency_exponent(code) == expected

    def test_unknown_currency_defaults_to_two(self) -> None:
        assert currency_exponent("ZWL") == 2

    @pytest.mark.parametrize("code", ["brl", "Brl", " brl "])
    def test_normalization_is_case_insensitive(self, code: str) -> None:
        assert normalize_currency(code) == "BRL"

    @pytest.mark.parametrize("code", ["BR", "BRLL", "B1L", "", "  "])
    def test_invalid_currency_rejected(self, code: str) -> None:
        with pytest.raises(InvalidAmountError):
            normalize_currency(code)

    def test_table_has_major_currencies(self) -> None:
        for code in ("BRL", "USD", "EUR", "GBP", "JPY"):
            assert code in CURRENCY_EXPONENTS


class TestMoneyConstruction:
    def test_accepts_decimal(self) -> None:
        money = Money(Decimal("10.50"), "BRL")
        assert money.amount == Decimal("10.50")
        assert money.currency == "BRL"

    def test_accepts_int(self) -> None:
        assert Money(10, "BRL").amount == Decimal("10")

    def test_rejects_float(self) -> None:
        with pytest.raises(InvalidAmountError, match="float is forbidden"):
            Money(10.5, "BRL")  # type: ignore[arg-type]

    def test_rejects_excess_precision(self) -> None:
        with pytest.raises(InvalidAmountError):
            Money(Decimal("10.555"), "BRL")

    def test_allows_precision_of_currency(self) -> None:
        assert Money(Decimal("10.555"), "KWD").amount == Decimal("10.555")

    def test_zero_decimal_currency_rejects_fraction(self) -> None:
        with pytest.raises(InvalidAmountError):
            Money(Decimal("10.5"), "JPY")

    def test_rejects_nan_and_infinity(self) -> None:
        with pytest.raises(InvalidAmountError):
            Money(Decimal("NaN"), "BRL")
        with pytest.raises(InvalidAmountError):
            Money(Decimal("Infinity"), "BRL")

    def test_parse_from_string(self) -> None:
        assert Money.parse("1234.56", "BRL").amount == Decimal("1234.56")

    def test_parse_rejects_garbage(self) -> None:
        with pytest.raises(InvalidAmountError):
            Money.parse("not-a-number", "BRL")

    def test_zero_factory(self) -> None:
        assert Money.zero("BRL").amount == Decimal("0.00")

    def test_from_minor_units(self) -> None:
        assert Money.from_minor(123456, "BRL").amount == Decimal("1234.56")
        assert Money.from_minor(500, "JPY").amount == Decimal("500")


class TestMinorUnits:
    @pytest.mark.parametrize(
        ("amount", "currency", "expected"),
        [
            ("10.50", "BRL", 1050),
            ("0.01", "BRL", 1),
            ("100", "JPY", 100),
            ("1.234", "KWD", 1234),
            ("0.00000001", "BTC", 1),
        ],
    )
    def test_conversion(self, amount: str, currency: str, expected: int) -> None:
        assert to_minor_units(Decimal(amount), currency) == expected

    def test_rejects_implicit_rounding(self) -> None:
        with pytest.raises(InvalidAmountError):
            to_minor_units(Decimal("10.555"), "BRL")

    def test_roundtrip(self) -> None:
        for minor in (0, 1, 999, 123456789):
            assert to_minor_units(from_minor_units(minor, "BRL"), "BRL") == minor

    def test_roundtrip_jpy(self) -> None:
        for minor in (0, 5, 12345):
            assert to_minor_units(from_minor_units(minor, "JPY"), "JPY") == minor

    def test_rejects_float_minor(self) -> None:
        with pytest.raises(InvalidAmountError):
            from_minor_units(10.5, "BRL")  # type: ignore[arg-type]


class TestArithmetic:
    def test_addition(self) -> None:
        assert (
            Money(Decimal("10.50"), "BRL") + Money(Decimal("0.50"), "BRL")
        ).amount == Decimal("11.00")

    def test_subtraction(self) -> None:
        assert (
            Money(Decimal("10.50"), "BRL") - Money(Decimal("0.50"), "BRL")
        ).amount == Decimal("10.00")

    def test_negation(self) -> None:
        assert (-Money(Decimal("10.50"), "BRL")).amount == Decimal("-10.50")

    def test_absolute(self) -> None:
        assert abs(Money(Decimal("-10.50"), "BRL")).amount == Decimal("10.50")

    def test_cross_currency_addition_rejected(self) -> None:
        with pytest.raises(CurrencyMismatchError):
            Money(Decimal("10.00"), "BRL") + Money(Decimal("10.00"), "USD")

    def test_cross_currency_comparison_rejected(self) -> None:
        with pytest.raises(CurrencyMismatchError):
            _ = Money(Decimal("10.00"), "BRL") < Money(Decimal("10.00"), "USD")

    def test_multiplication_by_int(self) -> None:
        assert (Money(Decimal("10.50"), "BRL") * 3).amount == Decimal("31.50")

    def test_multiplication_by_decimal(self) -> None:
        product = Money(Decimal("10.00"), "BRL") * Decimal("0.5")
        assert product.amount == Decimal("5.00")

    def test_multiplication_by_float_rejected(self) -> None:
        with pytest.raises(InvalidAmountError):
            Money(Decimal("10.00"), "BRL") * 0.5  # type: ignore[operator]

    def test_multiply_rounded(self) -> None:
        result = Money(Decimal("10.00"), "BRL").multiply_rounded(Decimal("0.075"))
        assert result.amount == Decimal("0.75")

    def test_equality(self) -> None:
        assert Money(Decimal("10.00"), "BRL") == Money(Decimal("10.00"), "BRL")
        assert Money(Decimal("10.00"), "BRL") != Money(Decimal("10.00"), "USD")

    def test_hashable(self) -> None:
        assert len({Money(Decimal("1.00"), "BRL"), Money(Decimal("1.00"), "BRL")}) == 1

    def test_ordering(self) -> None:
        assert Money(Decimal("1.00"), "BRL") < Money(Decimal("2.00"), "BRL")
        assert Money(Decimal("2.00"), "BRL") >= Money(Decimal("2.00"), "BRL")

    def test_is_zero_positive_negative(self) -> None:
        assert Money(Decimal("0.00"), "BRL").is_zero()
        assert Money(Decimal("0.01"), "BRL").is_positive()
        assert Money(Decimal("-0.01"), "BRL").is_negative()

    def test_as_str_is_fixed_scale(self) -> None:
        assert Money(Decimal("10"), "BRL").as_str() == "10.00"
        assert Money(Decimal("10"), "JPY").as_str() == "10"

    def test_str_includes_currency(self) -> None:
        assert str(Money(Decimal("10.50"), "BRL")) == "10.50 BRL"


class TestQuantize:
    @pytest.mark.parametrize(
        ("value", "policy", "expected"),
        [
            ("10.555", "HALF_UP", "10.56"),
            ("10.554", "HALF_UP", "10.55"),
            ("10.555", "DOWN", "10.55"),
            ("10.545", "HALF_EVEN", "10.54"),
        ],
    )
    def test_policies(self, value: str, policy: str, expected: str) -> None:
        assert quantize(Decimal(value), "BRL", policy) == Decimal(expected)

    def test_zero_decimal_currency(self) -> None:
        assert quantize(Decimal("10.6"), "JPY") == Decimal("11")

    def test_no_precision_loss_on_exact_values(self) -> None:
        assert quantize(Decimal("1234.56"), "BRL") == Decimal("1234.56")


class TestLargeValues:
    def test_handles_large_amounts_exactly(self) -> None:
        big = Decimal("999999999999999999.99")
        money = Money(big, "BRL")
        assert money.amount == big
        assert money.minor_units() == 99999999999999999999

    def test_no_float_rounding_artifacts(self) -> None:
        # 0.1 + 0.2 must be exactly 0.30, unlike binary floating point.
        total = Money(Decimal("0.10"), "BRL") + Money(Decimal("0.20"), "BRL")
        assert total.amount == Decimal("0.30")
        assert total.as_str() == "0.30"
