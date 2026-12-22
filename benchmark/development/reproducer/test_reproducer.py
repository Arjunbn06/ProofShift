"""Development-only reproducer test for the pricing tax-order bug.

Fails on benchmark/development/buggy (returns 180.0 instead of 176.0).
Passes on benchmark/development/correct and after applying valid_candidate.diff.
"""

import pytest

from pricing import calculate_line_total


def test_tax_applied_after_discount():
    # Subtotal: 200.00 -> 20% discount: 160.00 -> 10% tax on discounted: 176.00
    assert calculate_line_total(100.0, 2, discount_percent=20.0, tax_rate=0.10) == pytest.approx(176.0, abs=1e-9, rel=0)
