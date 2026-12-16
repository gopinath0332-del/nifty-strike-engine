"""Indian number formatting (lakh / crore grouping) for user-facing output."""

from __future__ import annotations


def inr(value: float, decimals: int = 0, sign: bool = False) -> str:
    """12345678.9 -> '1,23,45,678.90' (with decimals=2)."""
    text = f"{abs(float(value)):.{decimals}f}"
    int_part, _, frac = text.partition(".")
    if len(int_part) > 3:
        head, tail, groups = int_part[:-3], int_part[-3:], []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        int_part = ",".join(groups + [tail])
    body = int_part + (f".{frac}" if frac else "")
    if value < 0 and float(text) != 0.0:
        return "-" + body
    return ("+" if sign else "") + body


def rs(value: float, decimals: int = 0, sign: bool = False) -> str:
    """Rupee amount with the sign before the symbol: -52302 -> '-₹52,302'."""
    body = inr(value, decimals, sign)
    return body[0] + "₹" + body[1:] if body[:1] in "+-" else "₹" + body
