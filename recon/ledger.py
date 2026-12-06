"""Repository: loads the input files once, cleans them and indexes them for lookups.

Malformed rows are skipped (and counted) rather than crashing the run.
"""

import bisect
import csv
import math
import os
import re
from collections import defaultdict
from datetime import date, timedelta

from .model import BankLine, Customer, Invoice
from .money import to_paise
from .text import alnum, column_dayfirst, parse_iso


def _read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        out = []
        for row in csv.DictReader(f):
            # extra unnamed cells (row longer than the header) arrive as a list under key None: drop them
            out.append({(k or "").strip().lower().replace(" ", "_"): (v if isinstance(v, str) else "").strip()
                        for k, v in row.items() if k is not None})
        return out


def _trading_names(notes: str) -> list[str]:
    names = re.findall(r"(?:trades|trading|known|operates|doing business)\s+(?:as|under)\s+['\"“‘]?([^'\"”’,;.()]+)",
                       notes or "", flags=re.IGNORECASE)
    names += re.findall(r"(?:parent|holding|group) (?:company|co\.?|entity)\s*(?:is|:|,|-)?\s*['\"“‘]?([A-Za-z][^'\"”’,;.()]+)",
                        notes or "", flags=re.IGNORECASE)
    names += re.findall(r"(?:paid|settled|remitted) (?:by|from|through|via)\s+['\"“‘]?((?!(?:a|the|its|their|our)\b)"
                        r"[A-Za-z][^'\"”’,;.()]+?)(?:\s+(?:on behalf|for)\b|$|[,;.()])", notes or "", flags=re.IGNORECASE)
    names += re.findall(r"(?:formerly|previously|earlier)(?: known as| called| named)?\s+['\"“‘]?([A-Za-z][^'\"”’,;.()]+)",
                        notes or "", flags=re.IGNORECASE)
    bad = re.compile(r"gateway|cheque|neft|rtgs|imps|upi|bank|transfer|parent company$", re.IGNORECASE)
    return [n.strip() for n in names if len(alnum(n)) >= 4 and not bad.search(n.strip())]


CURRENCY_ALIASES = {"RS": "INR", "RS.": "INR", "₹": "INR", "INR": "INR", "US$": "USD", "$": "USD", "USD": "USD",
                    "€": "EUR", "EUR": "EUR", "£": "GBP", "GBP": "GBP"}


def normalize_currency(raw) -> str:
    c = (raw or "").strip().upper()
    if not c:
        return "INR"
    return CURRENCY_ALIASES.get(c, c if re.fullmatch(r"[A-Z]{3}", c) else "UNKNOWN")


class Ledger:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.skipped_rows = 0
        self.customers: dict[str, Customer] = {}
        self.invoices: dict[str, Invoice] = {}
        self.bank: dict[str, BankLine] = {}
        self.fx: dict[tuple[str, date], float] = {}
        self._load()
        self._index()

    # ---------- loading ----------
    def _load(self):
        d = self.data_dir
        for r in _read_csv(os.path.join(d, "customers.csv")):
            cid = r.get("customer_id")
            if not cid:
                self.skipped_rows += 1
                continue
            notes = r.get("notes", "")
            aliases = [a.strip().strip("'\"") for a in re.split(r"[;|,]", r.get("known_aliases", "")) if a.strip()]
            self.customers[cid] = Customer(
                customer_id=cid, legal_name=r.get("legal_name", ""), aliases=sorted(set(aliases)),
                trading_names=_trading_names(notes), notes=notes,
                uses_gateway=bool(re.search(r"gateway", notes, re.IGNORECASE)))

        inv_rows = _read_csv(os.path.join(d, "invoices.csv"))
        missing_due = []
        df_inv = column_dayfirst([r.get("invoice_date") for r in inv_rows] + [r.get("due_date") for r in inv_rows])
        for r in inv_rows:
            amt = to_paise(r.get("amount"))
            inv_d, due_d = parse_iso(r.get("invoice_date"), df_inv), parse_iso(r.get("due_date"), df_inv)
            if inv_d and due_d and due_d < inv_d:
                due_d = inv_d                      # a due date before the invoice date is a data error
            iid = r.get("invoice_id")
            if not iid or amt is None or amt <= 0 or iid in self.invoices or not (inv_d or due_d):
                self.skipped_rows += 1   # credit notes / zero / malformed rows are not receivables
                continue
            inv_d = inv_d or due_d
            if due_d is None:
                missing_due.append(iid)
            due_d = due_d or inv_d
            invno = r.get("invoice_no", "")
            digits = re.findall(r"\d+", invno)
            cid = r.get("customer_id", "")
            if cid not in self.customers:
                self.customers[cid] = Customer(customer_id=cid, legal_name="")
            self.invoices[iid] = Invoice(
                invoice_id=iid, customer_id=cid, invoice_no=invno, po_number=r.get("po_number", ""),
                description=r.get("description", ""), amount=amt, currency=normalize_currency(r.get("currency")),
                invoice_date=inv_d, due_date=due_d, serial=int(digits[-1]) if digits else None,
                invno_norm=alnum(invno), po_norm=alnum(r.get("po_number", "")))

        if missing_due:
            # a missing due date: the file's typical payment terms (median), not "due on the invoice date"
            terms = sorted((i.due_date - i.invoice_date).days for i in self.invoices.values() if i.invoice_id not in missing_due)
            typical = terms[len(terms) // 2] if terms else 30
            for iid in missing_due:
                inv = self.invoices.get(iid)
                if inv:
                    inv.due_date = inv.invoice_date + timedelta(days=typical)
        seen_ids = set()
        bank_rows = _read_csv(os.path.join(d, "bank.csv"))
        df_bank = column_dayfirst([r.get("date") for r in bank_rows])
        for r in bank_rows:
            amt, dt, tid = to_paise(r.get("amount_inr") or r.get("amount")), parse_iso(r.get("date"), df_bank), r.get("txn_id")
            if not tid or amt is None or dt is None or amt == 0 or tid in seen_ids:
                self.skipped_rows += 1
                continue
            seen_ids.add(tid)
            self.bank[tid] = BankLine(txn_id=tid, date=dt, description=(r.get("description") or "").upper(), amount=amt)

        fx_rows = _read_csv(os.path.join(d, "fx_rates.csv"))
        df_fx = column_dayfirst([r.get("date") for r in fx_rows])
        for r in fx_rows:
            dt = parse_iso(r.get("date"), df_fx)
            try:
                rate = float(r.get("inr_per_unit", ""))
            except ValueError:
                rate = None
            if dt and rate and 0 < rate < 1e7 and math.isfinite(rate) and r.get("currency"):
                self.fx[(normalize_currency(r["currency"]), dt)] = rate
        # FX-07: drop outliers (inverted or 1000x rows) against the currency's own median
        by_cur = defaultdict(list)
        for (cur, _), rate in self.fx.items():
            by_cur[cur].append(rate)
        for cur, rates in by_cur.items():
            med = sorted(rates)[len(rates) // 2]
            for k in [k for k, v in self.fx.items() if k[0] == cur and not (med / 5 <= v <= med * 5)]:
                del self.fx[k]
                self.skipped_rows += 1

    # ---------- indexes ----------
    def _index(self):
        self.by_customer = defaultdict(list)
        self.by_serial = defaultdict(list)
        self.by_invno = defaultdict(list)
        self.by_po = defaultdict(list)
        self.by_po_digit_tail = defaultdict(list)   # last 8 digits of an all-numeric PO
        self.invno_prefix_tokens = set()            # letters used in invoice numbers, e.g. KS
        for inv in self.invoices.values():
            self.by_customer[inv.customer_id].append(inv)
            if inv.serial is not None:
                self.by_serial[inv.serial].append(inv)
            if inv.invno_norm:
                self.by_invno[inv.invno_norm].append(inv)
            if len(inv.po_norm) >= 5:
                self.by_po[inv.po_norm].append(inv)
                if inv.po_norm.isdigit() and len(inv.po_norm) >= 8:
                    self.by_po_digit_tail[inv.po_norm[-8:]].append(inv)
            for tok in re.findall(r"[A-Za-z]+", inv.invoice_no):
                self.invno_prefix_tokens.add(tok.upper())
        for lst in self.by_customer.values():
            lst.sort(key=lambda i: (i.due_date, i.invoice_id))
        # INR invoices sorted by amount, for "who could this unidentified credit be" lookups
        self._inr_sorted = sorted((i.amount, i.invoice_id) for i in self.invoices.values() if i.currency == "INR")
        self._inr_amounts = [a for a, _ in self._inr_sorted]
        self.foreign_invoices = [i for i in self.invoices.values() if i.currency != "INR"]

    def inr_invoices_between(self, lo: int, hi: int) -> list[Invoice]:
        a = bisect.bisect_left(self._inr_amounts, lo)
        b = bisect.bisect_right(self._inr_amounts, hi)
        return [self.invoices[iid] for _, iid in self._inr_sorted[a:b]]

    def fx_rates(self, currency: str, day: date, slack: int) -> list[float]:
        return [r for k in range(-slack, slack + 1)
                if (r := self.fx.get((currency, day + timedelta(days=k)))) is not None]
