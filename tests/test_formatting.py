"""
tests/test_formatting.py
========================
Indian number format (lakh / crore grouping) helpers.
"""

from __future__ import annotations

import pytest

from src.formatting import inr, rs


@pytest.mark.parametrize("value, decimals, sign, expected", [
    (999, 0, False, "999"),
    (12345, 0, False, "12,345"),
    (100000, 0, False, "1,00,000"),
    (2398494, 0, False, "23,98,494"),
    (12345678.9, 2, False, "1,23,45,678.90"),
    (-52302, 0, False, "-52,302"),
    (1250, 0, True, "+1,250"),
    (0, 2, True, "+0.00"),
    (-0.001, 2, False, "0.00"),  # rounds to zero: no "-0.00"
])
def test_inr(value, decimals, sign, expected):
    assert inr(value, decimals, sign) == expected


def test_rs_puts_sign_before_symbol():
    assert rs(2398494) == "₹23,98,494"
    assert rs(300098.34, 2) == "₹3,00,098.34"
    assert rs(-52302) == "-₹52,302"
    assert rs(1250, sign=True) == "+₹1,250"
    assert rs(126870.46, 2, sign=True) == "+₹1,26,870.46"
