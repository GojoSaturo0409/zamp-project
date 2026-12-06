"""Exports for people (spreadsheets). Every cell is neutralised against formula injection (threat T16):
a value a spreadsheet would execute (=, +, -, @, tab, CR at the start) is prefixed with a single quote.
Numbers stay numbers; text from bank descriptions and emails never runs as a formula."""

import csv
import numbers

_DANGEROUS = ("=", "+", "-", "@", "\t", "\r", "＝", "＋", "－", "＠")


def csv_safe(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, numbers.Number):
        return value
    s = str(value).replace("\x00", "")
    return "'" + s if s.startswith(_DANGEROUS) else s


def write_csv(path: str, header: list[str], rows) -> int:
    n = 0
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
        w.writerow([csv_safe(h) for h in header])
        for r in rows:
            w.writerow([csv_safe(v) for v in r])
            n += 1
    return n


def export_exceptions(store, tenant_id: str, path: str) -> int:
    """The open exception queue, for a person to work in a spreadsheet."""
    rows = store.q("SELECT * FROM exceptions WHERE tenant_id=? ORDER BY exception_id", tenant_id)
    cols = list(rows[0].keys()) if rows else ["exception_id", "kind", "status"]
    return write_csv(path, cols, ([r[c] for c in cols] for r in rows))
