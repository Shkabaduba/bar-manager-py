"""Shared Decimal constants and rounding helpers for monetary calculations"""
from decimal import Decimal, ROUND_HALF_UP

ZERO = Decimal("0")
TWO_PLACES = Decimal("0.01")
FOUR_PLACES = Decimal("0.0001")


def quantize(amount: Decimal, places: Decimal) -> Decimal:
    return amount.quantize(places, rounding=ROUND_HALF_UP)


def round_money(amount: Decimal | None) -> Decimal:
    if amount is None:
        return Decimal("0.00")
    return quantize(Decimal(amount), TWO_PLACES)


def round_unit_cost(amount: Decimal) -> Decimal:
    return quantize(Decimal(amount), FOUR_PLACES)
