import pytest

from pricing import (
    apply_percentage_discount,
    calculate_bulk_total,
    calculate_line_total,
)


def test_apply_percentage_discount_standard_cases():
    assert apply_percentage_discount(100.0, 0.0) == pytest.approx(100.0, abs=1e-9, rel=0)
    assert apply_percentage_discount(100.0, 20.0) == pytest.approx(80.0, abs=1e-9, rel=0)
    assert apply_percentage_discount(49.99, 15.0) == pytest.approx(42.49, abs=1e-9, rel=0)
    assert apply_percentage_discount(75.0, 100.0) == pytest.approx(0.0, abs=1e-9, rel=0)


def test_apply_percentage_discount_validation():
    with pytest.raises(ValueError):
        apply_percentage_discount(-1.0, 10.0)
    with pytest.raises(ValueError):
        apply_percentage_discount(100.0, -5.0)
    with pytest.raises(ValueError):
        apply_percentage_discount(100.0, 105.0)


def test_calculate_bulk_total_tiers():
    assert calculate_bulk_total(10.0, 1) == pytest.approx(10.0, abs=1e-9, rel=0)
    assert calculate_bulk_total(10.0, 9) == pytest.approx(90.0, abs=1e-9, rel=0)
    assert calculate_bulk_total(10.0, 10) == pytest.approx(90.0, abs=1e-9, rel=0)
    assert calculate_bulk_total(10.0, 20) == pytest.approx(180.0, abs=1e-9, rel=0)


def test_calculate_line_total_discount_without_tax():
    assert calculate_line_total(100.0, 2, discount_percent=20.0, tax_rate=0.0) == pytest.approx(160.0, abs=1e-9, rel=0)


def test_calculate_line_total_tax_without_discount():
    assert calculate_line_total(100.0, 2, discount_percent=0.0, tax_rate=0.10) == pytest.approx(220.0, abs=1e-9, rel=0)


def test_calculate_line_total_zero_quantity():
    assert calculate_line_total(25.0, 0, discount_percent=10.0, tax_rate=0.08) == pytest.approx(0.0, abs=1e-9, rel=0)


def test_calculate_line_total_validation():
    with pytest.raises(ValueError):
        calculate_line_total(-10.0, 1)
    with pytest.raises(ValueError):
        calculate_line_total(10.0, -1)
    with pytest.raises(ValueError):
        calculate_line_total(10.0, 1, tax_rate=-0.05)
    with pytest.raises(ValueError):
        calculate_line_total(10.0, 1, tax_rate=1.5)
