"""Development-only pricing calculator fixture (BUGGY revision).

Intentional bug: calculate_line_total applies tax to the pre-discount subtotal
instead of the discounted subtotal.

WARNING: Development-only fixture. Never include in the final scored benchmark.
"""

from decimal import Decimal, ROUND_HALF_UP

_CENT = Decimal("0.01")


def _to_decimal(value: float | int | str) -> Decimal:
    return Decimal(str(value))


def _round_money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def apply_percentage_discount(amount: float, discount_percent: float) -> float:
    """Apply a percentage discount (0 to 100 inclusive) to a non-negative amount."""
    amt = _to_decimal(amount)
    pct = _to_decimal(discount_percent)

    if amt < 0:
        raise ValueError("amount must be non-negative")
    if pct < 0 or pct > 100:
        raise ValueError("discount_percent must be between 0 and 100")

    factor = Decimal("1") - (pct / Decimal("100"))
    return float(_round_money(amt * factor))


def calculate_bulk_total(
    unit_price: float,
    quantity: int,
    bulk_threshold: int = 10,
    bulk_discount_percent: float = 10.0,
) -> float:
    """Calculate total price applying bulk_discount_percent at or above bulk_threshold."""
    price = _to_decimal(unit_price)
    if price < 0:
        raise ValueError("unit_price must be non-negative")
    if quantity < 0:
        raise ValueError("quantity must be non-negative")
    if bulk_threshold <= 0:
        raise ValueError("bulk_threshold must be positive")

    subtotal = float(_round_money(price * quantity))
    if quantity >= bulk_threshold:
        return apply_percentage_discount(subtotal, bulk_discount_percent)
    return subtotal


def calculate_line_total(
    unit_price: float,
    quantity: int,
    discount_percent: float = 0.0,
    tax_rate: float = 0.0,
) -> float:
    """Calculate line total after discount and sales tax."""
    price = _to_decimal(unit_price)
    rate = _to_decimal(tax_rate)

    if price < 0:
        raise ValueError("unit_price must be non-negative")
    if quantity < 0:
        raise ValueError("quantity must be non-negative")
    if rate < 0 or rate > 1:
        raise ValueError("tax_rate must be between 0 and 1")

    subtotal = _round_money(price * quantity)
    discounted = _to_decimal(apply_percentage_discount(float(subtotal), discount_percent))
    # INTENTIONAL BUG: tax is calculated on the undiscounted subtotal instead of discounted.
    tax = _round_money(subtotal * rate)
    return float(_round_money(discounted + tax))
