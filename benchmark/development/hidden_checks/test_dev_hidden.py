"""Development-only hidden behavior verification fixture.

WARNING: Used ONLY to test the platform verification pipeline locally.
Final scored benchmark hidden answers MUST stay outside the shared repository.
"""

import pytest

from pricing import calculate_line_total


def test_discounted_tax_multiple_rates_and_rounding():
    # Subtotal 150.00 -> 15% discount = 127.50 -> 8% tax = 10.20 -> total = 137.70
    assert calculate_line_total(50.0, 3, discount_percent=15.0, tax_rate=0.08) == pytest.approx(137.7, abs=1e-9, rel=0)
    # Subtotal 59.97 -> 10% discount = 53.97 -> 7% tax = 3.78 -> total = 57.75
    assert calculate_line_total(19.99, 3, discount_percent=10.0, tax_rate=0.07) == pytest.approx(57.75, abs=1e-9, rel=0)
    # 100% discount means zero tax and zero total
    assert calculate_line_total(49.99, 2, discount_percent=100.0, tax_rate=0.20) == pytest.approx(0.0, abs=1e-9, rel=0)
