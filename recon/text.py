"""Small text helpers used by several stages."""

import re
from datetime import date, timedelta

from .config import LEGAL_SUFFIXES

MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
WEEKDAYS = {d: i for i, d in enumerate(["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"])}


def alnum(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def strip_legal_suffix(name: str) -> str:
    n = re.sub(r"[.,]", " ", (name or "").upper())
    n = re.sub(r"\s+", " ", n).strip()
    changed = True
    while changed:
        changed = False
        for suf in LEGAL_SUFFIXES:
            s = suf.replace(".", "").strip()
            if n.endswith(" " + s):
                n = n[: -len(s) - 1].strip()
                changed = True
    return n


def parse_iso(s: str, dayfirst: bool = True) -> date | None:
    """ISO first; then DD/MM/YYYY (or MM/DD when the column says so), DD-Mon-YYYY, YYYY/M/D, with or without time."""
    s = (s or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        pass
    if re.match(r"^\d{4}-\d", s) or re.match(r"^\d{1,2}[/.-]\d{1,2}[/.-]\d", s):
        s = s.split("T")[0].split(" ")[0]
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$", s)
    if m:
        y, mo, d = map(int, m.groups())
        return _safe_date(y, mo, d)
    m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})$", s)
    if m:
        a, b, y = map(int, m.groups())
        y = y + 2000 if y < 100 else y
        return _safe_date(y, b, a) if dayfirst else _safe_date(y, a, b)
    m = re.match(r"^(\d{1,2})[-/ ]([A-Za-z]{3})[A-Za-z]*[-/ ,]+(\d{2,4})$", s)
    if m and m.group(2).lower() in MONTHS:
        y = int(m.group(3))
        return _safe_date(y + 2000 if y < 100 else y, MONTHS[m.group(2).lower()], int(m.group(1)))
    return None


def _safe_date(y, mo, d):
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def column_dayfirst(values) -> bool:
    """DD/MM vs MM/DD decided once per column: MM/DD only if some value can only be read that way."""
    for v in values:
        m = re.match(r"^\s*(\d{1,2})[-/.](\d{1,2})[-/.]\d{2,4}", v or "")
        if m and int(m.group(2)) > 12 >= int(m.group(1)):
            return False
    return True


def _last_day_of_month(day: int, ref: date) -> date | None:
    """'paid on the 3rd': the most recent 3rd on or before ref."""
    y, mo = ref.year, ref.month
    for _ in range(3):
        try:
            d = date(y, mo, day)
            if d <= ref:
                return d
        except ValueError:
            pass
        mo -= 1
        if mo == 0:
            y, mo = y - 1, 12
    return None


def _year_for(month: int, day: int, ref: date) -> date | None:
    """A day-month without a year: choose the occurrence closest to (and normally before) ref."""
    best = None
    for y in (ref.year - 1, ref.year, ref.year + 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if best is None or abs((d - ref).days) < abs((best - ref).days):
            best = d
    return best


DATE_PATTERNS = [
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "ymd"),
    (re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b"), "dmy"),
    (re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{2})\b(?![/.-]?\d)"), "dmy2"),
    # EM-13: "paid on 3/8" - day/month with no year, only after a date cue (never inside "INV-27/00143")
    (re.compile(r"\b(?:on|dated|dt\.?|date:?|dt:)\s+(\d{1,2})[/.](\d{1,2})(?![\d/.]*\d)", re.IGNORECASE), "dm"),
    (re.compile(r"\b(?:on\s+)?the\s+(\d{1,2})(?:st|nd|rd|th)\b(?!\s+(?:of\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec))",
                re.IGNORECASE), "dom"),
    (re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?(?:,?\s+(\d{4}))?\b",
                re.IGNORECASE), "dmon"),
    (re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b",
                re.IGNORECASE), "mond"),
]


def find_dates(text: str, ref: date | None) -> list[tuple[int, date]]:
    """All dates in text as (position, date). Relative words resolve against ref."""
    out = []
    for rx, kind in DATE_PATTERNS:
        for m in rx.finditer(text):
            try:
                if kind == "ymd":
                    d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                elif kind == "dmy":
                    d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
                elif kind == "dmy2":
                    d = date(2000 + int(m.group(3)), int(m.group(2)), int(m.group(1)))
                elif kind == "dm":
                    mo, dy = int(m.group(2)), int(m.group(1))
                    d = _year_for(mo, dy, ref) if ref and 1 <= mo <= 12 else None
                elif kind == "dom":
                    d = _last_day_of_month(int(m.group(1)), ref) if ref else None
                elif kind == "dmon":
                    mo, dy = MONTHS[m.group(2)[:3].lower()], int(m.group(1))
                    d = date(int(m.group(3)), mo, dy) if m.group(3) else (_year_for(mo, dy, ref) if ref else None)
                else:
                    mo, dy = MONTHS[m.group(1)[:3].lower()], int(m.group(2))
                    d = date(int(m.group(3)), mo, dy) if m.group(3) else (_year_for(mo, dy, ref) if ref else None)
            except (ValueError, KeyError):
                d = None
            if d:
                out.append((m.start(), d))
    if ref:
        low = text.lower()
        for word, delta in (("day before yesterday", 2), ("yesterday", 1), ("today", 0), ("aaj", 0)):
            for m in re.finditer(rf"\b{word}\b", low):
                out.append((m.start(), ref - timedelta(days=delta)))
        for m in re.finditer(r"\b(?:on|last|this past)\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", low):
            wd = WEEKDAYS[m.group(1)]
            back = (ref.weekday() - wd) % 7
            out.append((m.start(), ref - timedelta(days=back)))
    return sorted(out)
