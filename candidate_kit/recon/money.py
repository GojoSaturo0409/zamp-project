"""Money as integer paise, and parsing of the many ways people write Indian amounts."""

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN

LAKH = Decimal(100_000)
CRORE = Decimal(10_000_000)

_NUM = r"(\d{1,3}(?:,\d{2,3})*(?:\.\d+)?|\d+(?:\.\d+)?)"
_CUR = r"(₹|rs\.?|inr|usd|us\$|\$|eur|€)"
AMOUNT_RE = re.compile(
    rf"{_CUR}\s*{_NUM}\s*(lakhs?|lacs?|crores?|cr\b|l\b)?|{_NUM}\s*(lakhs?|lacs?|crores?)\b|{_NUM}\s*{_CUR}",
    re.IGNORECASE)


def to_paise(value) -> int | None:
    """'1,23,900.00' / 123900 / '123900.5' -> 12390000 / ... ; None if not a number."""
    if value is None:
        return None
    s = str(value).strip().replace(",", "").replace("₹", "").replace("/-", "")
    s = re.sub(r"^(?:INR|RS\.?|USD|US\$|EUR|€|\$)\s*", "", s, flags=re.IGNORECASE).strip()
    neg = s.startswith("(") and s.endswith(")")          # accounting negative: (123900)
    s = s.strip("()").strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if not d.is_finite() or abs(d) >= Decimal(10) ** 15:      # "1e308" is corruption, not money
        return None
    paise = int((d * 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
    return -paise if neg else paise


def fmt(paise: int) -> str:
    return f"{paise / 100:,.2f}"


class ParsedAmount:
    """An amount found in free text. `tolerance` is how precisely it was written, in paise."""
    __slots__ = ("paise", "currency", "tolerance", "start", "end")

    def __init__(self, paise, currency, tolerance, start, end):
        self.paise, self.currency, self.tolerance, self.start, self.end = paise, currency, tolerance, start, end

    def __repr__(self):
        return f"ParsedAmount({fmt(self.paise)} {self.currency} ±{self.tolerance / 100:g})"


def _currency(tok: str | None) -> str:
    t = (tok or "").lower()
    if t in ("$", "usd", "us$"):
        return "USD"
    if t in ("eur", "€"):
        return "EUR"
    return "INR"


def parse_amounts(text: str, lakh_tolerance_paise: int = 50_000) -> list[ParsedAmount]:
    out = []
    for m in AMOUNT_RE.finditer(text):
        cur, num, unit = None, None, None
        if m.group(2):
            cur, num, unit = m.group(1), m.group(2), m.group(3)
        elif m.group(4):
            num, unit = m.group(4), m.group(5)
        else:
            num, cur = m.group(6), m.group(7)
        try:
            d = Decimal(num.replace(",", ""))
        except InvalidOperation:
            continue
        unit = (unit or "").lower()
        tol = 1
        if unit.startswith(("lakh", "lac")) or unit == "l":
            # precision follows the written decimals: 0.52 lakh -> +/- 0.005 lakh
            decimals = len(num.split(".")[1]) if "." in num else 0
            step = LAKH / (Decimal(10) ** decimals)
            d = d * LAKH
            tol = max(int(step * 100 / 2), 1)
            tol = min(tol, lakh_tolerance_paise) if decimals >= 2 else tol
        elif unit.startswith("cr"):
            decimals = len(num.split(".")[1]) if "." in num else 0
            d = d * CRORE
            tol = max(int(CRORE / (Decimal(10) ** decimals) * 100 / 2), 1)
        if not d.is_finite() or abs(d) >= Decimal(10) ** 15:     # absurd figures are noise, not amounts
            continue
        try:
            paise = int((d * 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
        except InvalidOperation:
            continue
        if paise <= 0:
            continue
        out.append(ParsedAmount(paise, _currency(cur), tol, m.start(), m.end()))
    return out
