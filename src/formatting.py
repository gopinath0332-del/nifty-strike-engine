"""
src/formatting.py
=================
Indian number formatting (lakh / crore grouping) for every user-facing amount:
``inr(2398494) -> "23,98,494"``, ``rs(-52302) -> "-₹52,302"``.

Never use Python's ``:,`` format spec for money here: it gives US grouping.
"""

from __future__ import annotations


def inr(value: float, decimals: int = 0, sign: bool = False) -> str:
    """Group digits the Indian way: last 3, then every 2. ``sign`` adds '+' to positives."""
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
    """Rupee amount with the sign before the symbol: ``-₹52,302``, ``+₹1,250``."""
    body = inr(value, decimals, sign)
    return body[0] + "₹" + body[1:] if body[:1] in "+-" else "₹" + body
