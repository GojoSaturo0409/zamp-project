"""The assignment's file layout (customers/invoices/bank/fx_rates CSVs + remittances/) as a connector.

Ingest is idempotent: running it twice over the same folder creates nothing new. Malformed rows are
counted and skipped (reported), never guessed.
"""

from __future__ import annotations

import csv
import hashlib
import os
from datetime import date

from ..domain import CanonicalPayment
from ..money import Money
from .base import Connector


class KitFolder(Connector):
    name = "kit_csv"

    def __init__(self, folder, entity_id="KS", account_id="KS-INR-01", currency="INR"):
        self.folder, self.entity_id, self.account_id, self.currency = folder, entity_id, account_id, currency
        self.rejected: list[str] = []

    def health(self):
        ok = all(os.path.exists(os.path.join(self.folder, f)) for f in ("bank.csv", "invoices.csv", "customers.csv"))
        return {"connector": self.name, "ok": ok}

    def _rows(self, name):
        p = os.path.join(self.folder, name)
        if not os.path.exists(p):
            return []
        with open(p, newline="", encoding="utf-8", errors="replace") as f:
            return list(csv.DictReader(f))

    def ingest(self, ledger, tenant) -> dict:
        stats = {"customers": 0, "invoices": 0, "payments": 0, "fx": 0, "documents": 0, "rejected": 0}
        ledger.register_entity(tenant, self.entity_id, self.currency, "IN", "Kestrel Supplies")
        for r in self._rows("customers.csv"):
            cid = (r.get("customer_id") or "").strip()
            if not cid:
                self.rejected.append(f"customer row without id: {r}")
                continue
            aliases = [a.strip() for a in (r.get("known_aliases") or "").split(";") if a.strip()]
            ledger.upsert_customer(tenant, cid, self.entity_id, (r.get("legal_name") or "").strip(), aliases,
                                   r.get("notes") or "")
            stats["customers"] += 1
        for r in self._rows("invoices.csv"):
            try:
                ccy = (r["currency"] or "").strip().upper()
                amt = Money.parse(r["amount"], ccy).minor
                if amt <= 0:
                    raise ValueError("non-positive invoice")
                created = ledger.import_invoice(tenant, r["invoice_id"].strip(), self.entity_id, r["customer_id"].strip(),
                                                ccy, amt, date.fromisoformat(r["invoice_date"].strip()),
                                                date.fromisoformat(r["due_date"].strip()), r.get("invoice_no", ""),
                                                r.get("po_number", ""), r.get("description", ""), source=self.name)
                stats["invoices"] += created
            except (KeyError, ValueError, AttributeError) as e:
                self.rejected.append(f"invoice {r.get('invoice_id')}: {e}")
        for r in self._rows("bank.csv"):
            try:
                amt = Money.parse(r["amount_inr"], self.currency).minor
                d = date.fromisoformat(r["date"].strip())
                p = CanonicalPayment(source_ref=r["txn_id"].strip(), account_id=self.account_id, entity_id=self.entity_id,
                                     currency=self.currency, amount_minor=amt, value_date=d, booking_date=d,
                                     status="booked", payer_text=r.get("description", ""), reference="",
                                     remittance="", source=self.name)
                res = ledger.import_payment(tenant, p, payment_id=r["txn_id"].strip())
                stats["payments"] += res["created"]
            except (KeyError, ValueError, AttributeError) as e:
                self.rejected.append(f"bank {r.get('txn_id')}: {e}")
        for r in self._rows("fx_rates.csv"):
            try:
                ledger.add_fx_rate(tenant, date.fromisoformat(r["date"].strip()), r["currency"].strip().upper(),
                                   self.currency, r["inr_per_unit"].strip(), self.name)
                stats["fx"] += 1
            except (KeyError, ValueError, AttributeError) as e:
                self.rejected.append(f"fx {r}: {e}")
        rem = os.path.join(self.folder, "remittances")
        if os.path.isdir(rem):
            for name in sorted(os.listdir(rem)):
                path = os.path.join(rem, name)
                if not os.path.isfile(path) or os.path.getsize(path) > 20 * 1024 * 1024:
                    continue
                with open(path, "rb") as fh:
                    data = fh.read()
                sha = hashlib.sha256(data).hexdigest()
                kind = "email" if name.lower().endswith(".txt") else "attachment"
                stats["documents"] += ledger.add_document(tenant, f"doc:{name}", sha, name, kind, data, self.name)
        stats["rejected"] = len(self.rejected)
        return stats
