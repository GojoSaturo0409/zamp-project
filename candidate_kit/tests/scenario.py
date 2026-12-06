"""Builder for small, fully controlled reconciliation datasets, plus a scriptable fake LLM.

Every adversarial test describes its world with this builder, so the engine is exercised end
to end through solve() exactly as run.py calls it (files on disk, prices dict, llm object).
"""

import csv
import os
import random
import shutil
import sys
import tempfile
import threading
import time
from datetime import date, timedelta

KIT = os.environ.get("KESTREL_KIT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if KIT not in sys.path:
    sys.path.insert(0, KIT)

from solve import solve  # noqa: E402

D0 = date(2026, 8, 1)


def d(offset: int) -> str:
    return (D0 + timedelta(days=offset)).isoformat()


class FakeLLM:
    """Answers image transcriptions from a dict {image basename: text}; can fail, stall or overspend."""

    def __init__(self, transcripts=None, cost=0.0003, fail=None, delay=0.0, text_reply=None):
        self.transcripts = transcripts or {}
        self.cost, self.fail, self.delay, self.text_reply = cost, fail, delay, text_reply
        self.spent_usd = 0.0
        self.calls = 0
        self.prompts = []
        self._lock = threading.Lock()

    def complete(self, prompt, model="anthropic/claude-haiku-5.5", max_tokens=512, system=None, json_mode=False,
                 temperature=0.0, images=None):
        with self._lock:
            if self.spent_usd >= 0.50:
                raise RuntimeError("BudgetExceeded")
            self.calls += 1
            self.prompts.append((system, prompt, images))
        if self.delay:
            time.sleep(self.delay)
        if self.fail == "raise":
            raise RuntimeError("HTTP 500")
        with self._lock:
            self.spent_usd += self.cost
        if self.fail == "garbage":
            return "\x00{{not json at all"
        if self.fail == "empty":
            return ""
        if images:
            return self.transcripts.get(os.path.basename(images[0]), "")
        return self.text_reply or ""


class Scenario:
    def __init__(self, noise: int = 6, seed: int = 7):
        self.customers, self.invoices, self.bank, self.fx, self.emails = [], [], [], [], []
        self.images = []
        self.raw_bank_rows = []
        self._serial = 300
        self.rng = random.Random(seed)
        self.fx_rate("USD", 83.0)
        self.fx_rate("EUR", 90.0)
        for k in range(noise):
            self._noise_customer(k)

    # ---------- builders ----------
    def customer(self, cid, legal, aliases="", notes=""):
        self.customers.append({"customer_id": cid, "legal_name": legal, "known_aliases": aliases, "notes": notes})
        return cid

    def invoice(self, iid, cid, amount, due, currency="INR", inv_date=None, po=None, invno=None, desc=None, serial=None):
        if serial is None:
            self._serial += 1
            serial = self._serial
        self.invoices.append({
            "invoice_id": iid, "customer_id": cid, "invoice_no": invno or f"KS/26-27/{serial:04d}",
            "po_number": po or f"PO-{self.rng.randint(1000, 9999)}",
            "description": desc or f"Equipment hire - Pune - {['Jul', 'Aug', 'Sep'][self.rng.randint(0, 2)]} 2026",
            "amount": f"{amount:.2f}", "currency": currency,
            "invoice_date": d(due - 30) if inv_date is None else d(inv_date), "due_date": d(due)})
        return iid

    def invno(self, iid):
        return next(i["invoice_no"] for i in self.invoices if i["invoice_id"] == iid)

    def bank_line(self, tid, day, desc, amount):
        self.bank.append({"txn_id": tid, "date": d(day), "description": desc, "amount_inr": f"{amount:.2f}"})
        return tid

    def fx_rate(self, cur, base, drift=0.0):
        self.fx = [r for r in self.fx if r["currency"] != cur]
        for k in range(-60, 150):
            self.fx.append({"date": d(k), "currency": cur, "inr_per_unit": f"{base + drift * k:.4f}"})

    def email(self, name, day, body, sender="ap@cust.example", attachment=None):
        hdr = f"From: {sender}\nDate: {d(day)}\n"
        if attachment:
            hdr += f"Attachment: {attachment}\n"
            self.images.append(attachment)
        self.emails.append((name, hdr + "\n" + body))

    def _noise_customer(self, k):
        names = ["Amber Tiles", "Banyan Retail", "Cobalt Pumps", "Delta Fasteners", "Ember Paints", "Fern Organics",
                 "Garnet Cables", "Helix Valves"]
        cid = self.customer(f"N{k:02d}", f"{names[k % len(names)]} Pvt Ltd", names[k % len(names)].upper())
        for j in range(3):
            amt = self.rng.randint(10_000, 400_000) + self.rng.randint(0, 99) / 100
            due = 5 + 9 * j + k
            iid = self.invoice(f"IN{k}{j}", cid, amt, due)
            if j < 2:
                self.bank_line(f"BN{k}{j}", due + 2, f"NEFT CR {names[k % len(names)].upper()} PVT LTD", amt)

    # ---------- run ----------
    def write(self, folder):
        os.makedirs(os.path.join(folder, "remittances"), exist_ok=True)

        def w(name, rows, cols):
            with open(os.path.join(folder, name), "w", newline="") as f:
                wr = csv.DictWriter(f, fieldnames=cols)
                wr.writeheader()
                wr.writerows(rows)
        w("customers.csv", self.customers, ["customer_id", "legal_name", "known_aliases", "notes"])
        w("invoices.csv", self.invoices, ["invoice_id", "customer_id", "invoice_no", "po_number", "description",
                                           "amount", "currency", "invoice_date", "due_date"])
        w("bank.csv", self.bank, ["txn_id", "date", "description", "amount_inr"])
        w("fx_rates.csv", self.fx, ["date", "currency", "inr_per_unit"])
        for name, text in self.emails:
            with open(os.path.join(folder, "remittances", name), "w") as f:
                f.write(text)
        for img in self.images:
            with open(os.path.join(folder, "remittances", img), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0fakejpeg:" + img.encode())

    def run(self, prices=None, llm=None):
        folder = tempfile.mkdtemp(prefix="kestrel_t_")
        try:
            self.write(folder)
            return Result(solve(folder, prices or {}, llm))
        finally:
            shutil.rmtree(folder, ignore_errors=True)


class Result:
    def __init__(self, raw):
        self.raw = raw
        self.matches = {(frozenset(g["bank_ids"]), frozenset(g["invoice_ids"])) for g in raw.get("matches", [])}
        self.reviews = {(frozenset(g["bank_ids"]), frozenset(g["invoice_ids"])) for g in raw.get("needs_review", [])}

    @staticmethod
    def _k(banks, invs):
        return (frozenset([banks] if isinstance(banks, str) else banks), frozenset([invs] if isinstance(invs, str) else invs))

    def matched(self, banks, invs):
        return self._k(banks, invs) in self.matches

    def reviewed(self, banks, invs):
        return self._k(banks, invs) in self.reviews

    def bank_matched(self, b):
        return any(b in k[0] for k in self.matches)

    def invoice_matched(self, i):
        return any(i in k[1] for k in self.matches)

    def bank_anywhere(self, b):
        return any(b in k[0] for k in self.matches | self.reviews)

    def invoice_anywhere(self, i):
        return any(i in k[1] for k in self.matches | self.reviews)
