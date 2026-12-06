"""Invoice & Ledger + Payment Lifecycle services: the only code that changes financial state.

Every public write: one BEGIN IMMEDIATE transaction containing the state change, its events (outbox)
and an audit record. A retried call with the same idempotency key returns the first outcome.
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal

from . import events as ev
from .clock import Clock
from .domain import (ADJUSTMENT_KINDS, AllocationPlan, CanonicalPayment, JournalEntry, JournalLine,
                     PaymentLifecycle)
from .money import Money
from .store import InvariantViolation, Store


class PeriodLocked(Exception):
    pass


class PlanRejected(Exception):
    pass


FX_LINE_TOLERANCE = Decimal("0.03")      # a cross-currency line must match its recorded rate within 3%


def _check_fx_line(ln, pay_ccy, inv_ccy):
    """Cross-currency allocation lines must carry the rate used and be consistent with it."""
    if not ln.fx_rate:
        raise InvariantViolation("cross-currency allocation without an FX rate")
    try:
        rate = Decimal(str(ln.fx_rate))
    except Exception:  # noqa: BLE001
        raise InvariantViolation("bad FX rate") from None
    if not rate.is_finite() or rate <= 0:
        raise InvariantViolation("bad FX rate")
    implied = Money(ln.inv_minor, inv_ccy).convert(rate, pay_ccy).minor
    if abs(implied - ln.pay_minor) > FX_LINE_TOLERANCE * max(implied, 1):
        raise InvariantViolation(f"cross-currency line {ln.pay_minor} {pay_ccy} vs {ln.inv_minor} {inv_ccy} at {rate} "
                                 f"is off by more than {FX_LINE_TOLERANCE:.0%}")


def period_of(d) -> str:
    d = d if isinstance(d, date) else date.fromisoformat(str(d)[:10])
    return f"{d.year:04d}-{d.month:02d}"


class LedgerService:
    def __init__(self, store: Store, clock: Clock | None = None):
        self.s = store
        self.clock = clock or Clock()

    # ---------------- master data ----------------
    def register_entity(self, tenant, entity_id, functional_currency, jurisdiction, name=""):
        with self.s.tx() as c:
            c.execute("INSERT OR IGNORE INTO entities VALUES(?,?,?,?,?)",
                      (tenant, entity_id, name, functional_currency, jurisdiction))

    def upsert_customer(self, tenant, customer_id, entity_id, legal_name, aliases=(), notes=""):
        with self.s.tx() as c:
            c.execute("INSERT INTO customers VALUES(?,?,?,?,?,?) ON CONFLICT(tenant_id, customer_id) DO UPDATE SET "
                      "legal_name=excluded.legal_name, aliases=excluded.aliases, notes=excluded.notes",
                      (tenant, customer_id, entity_id, legal_name, json.dumps(sorted(set(aliases))), notes))

    def add_fx_rate(self, tenant, day, currency, quote, rate, source):
        with self.s.tx() as c:
            c.execute("INSERT OR IGNORE INTO fx_rates VALUES(?,?,?,?,?,?)", (tenant, str(day), currency, quote, str(rate), source))

    def add_document(self, tenant, document_id, sha256, name, kind, content, source):
        with self.s.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO documents VALUES(?,?,?,?,?,?,?,?)",
                            (tenant, document_id, sha256, name, kind, content, source, self.clock.iso()))
            if cur.rowcount:
                self.s.append_event(c, ev.make("PaymentEvidenceReceived", tenant, document_id,
                                               {"document_id": document_id, "sha256": sha256, "name": name}, source,
                                               key_parts=(document_id, sha256)))
            return bool(cur.rowcount)

    def import_invoice(self, tenant, invoice_id, entity_id, customer_id, currency, amount_minor, issue_date, due_date,
                       invoice_no="", po_number="", description="", source="erp") -> bool:
        with self.s.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO invoices(tenant_id,invoice_id,entity_id,customer_id,invoice_no,po_number,"
                            "description,currency,amount_minor,issue_date,due_date) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (tenant, invoice_id, entity_id, customer_id, invoice_no, po_number, description, currency,
                             amount_minor, str(issue_date), str(due_date)))
            if not cur.rowcount:
                old = self._inv(c, tenant, invoice_id)
                if (old["amount_minor"], old["currency"], old["customer_id"]) != (amount_minor, currency, customer_id):
                    # an amended invoice is not an overwrite: the amendment arrives as an adjustment / credit note
                    self.s.audit(c, tenant, source, "invoice.conflicting_reimport", invoice_id,
                                 {"stored": old["amount_minor"], "incoming": amount_minor}, self.clock.iso())
                return False
            self.s.append_event(c, ev.make("InvoiceImported", tenant, invoice_id, {
                "invoice_id": invoice_id, "customer_id": customer_id, "amount_minor": amount_minor, "currency": currency,
                "due_date": str(due_date)}, source, key_parts=(invoice_id,)))
            self.s.audit(c, tenant, source, "invoice.import", invoice_id, {"amount": amount_minor, "ccy": currency},
                         self.clock.iso())
            return True

    def cancel_invoice(self, tenant, invoice_id, reason, actor):
        with self.s.tx() as c:
            if self._live_allocations(c, tenant, invoice_id=invoice_id):
                raise InvariantViolation("cannot cancel an invoice with live allocations; reverse them first")
            c.execute("UPDATE invoices SET status='cancelled', version=version+1 WHERE tenant_id=? AND invoice_id=?",
                      (tenant, invoice_id))
            self.s.audit(c, tenant, actor, "invoice.cancel", invoice_id, {"reason": reason}, self.clock.iso())

    # ---------------- payments ----------------
    def import_payment(self, tenant, p: CanonicalPayment, payment_id: str | None = None) -> dict:
        """Idempotent by payment_id and by cross-source fingerprint. Returns {payment_id, created, duplicate_of}."""
        pid = payment_id or f"{p.source}:{p.source_ref}"
        fp = p.fingerprint()
        with self.s.tx() as c:
            if c.execute("SELECT 1 FROM payments WHERE tenant_id=? AND payment_id=?", (tenant, pid)).fetchone():
                return {"payment_id": pid, "created": False, "duplicate_of": None}
            if fp:
                dup = c.execute("SELECT payment_id, status FROM payments WHERE tenant_id=? AND fingerprint=?",
                                (tenant, fp)).fetchone()
                if dup:
                    if dup["status"] == "pending" and p.status == "booked":
                        self._transition(c, tenant, dup["payment_id"], "booked", p.source)
                    self.s.audit(c, tenant, p.source, "payment.duplicate_source", pid, {"same_as": dup["payment_id"]},
                                 self.clock.iso())
                    return {"payment_id": dup["payment_id"], "created": False, "duplicate_of": dup["payment_id"]}
            c.execute("INSERT INTO payments(tenant_id,payment_id,entity_id,account_id,currency,amount_minor,value_date,"
                      "booking_date,status,payer_text,reference,remittance,source,fingerprint) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (tenant, pid, p.entity_id, p.account_id, p.currency, p.amount_minor, str(p.value_date),
                       str(p.booking_date) if p.booking_date else None, p.status, p.payer_text, p.reference, p.remittance,
                       p.source, fp))
            self.s.append_event(c, ev.make("BankTransactionImported", tenant, pid, {
                "payment_id": pid, "amount_minor": p.amount_minor, "currency": p.currency, "value_date": str(p.value_date),
                "booking_date": str(p.booking_date) if p.booking_date else None, "account_id": p.account_id,
                "status": p.status, "payer_text": p.payer_text, "reference": p.reference}, p.source,
                key_parts=(pid,), occurred_at=f"{p.value_date}T00:00:00+00:00", aggregate_version=1))
            self.s.audit(c, tenant, p.source, "payment.import", pid, {"amount": p.amount_minor, "ccy": p.currency},
                         self.clock.iso())
        return {"payment_id": pid, "created": True, "duplicate_of": None}

    def _transition(self, c, tenant, pid, to, actor):
        row = c.execute("SELECT status, version FROM payments WHERE tenant_id=? AND payment_id=?", (tenant, pid)).fetchone()
        PaymentLifecycle.check(row["status"], to)
        c.execute("UPDATE payments SET status=?, version=version+1 WHERE tenant_id=? AND payment_id=? AND version=?",
                  (to, tenant, pid, row["version"]))
        self.s.audit(c, tenant, actor, f"payment.{to}", pid, {"from": row["status"]}, self.clock.iso())

    def confirm_payment(self, tenant, pid, actor="bank"):
        with self.s.tx() as c:
            self._transition(c, tenant, pid, "booked", actor)
            self.s.append_event(c, ev.make("PaymentConfirmed", tenant, pid, {"payment_id": pid}, actor, key_parts=(pid,)))

    def reverse_payment(self, tenant, pid, reversal_id, reason, on_date, actor="bank") -> dict:
        """Compensating action, never a delete: reverse every live allocation of the payment, undo the adjustments
        booked with it, mark the payment reversed. Booked in the period of `on_date`; if an original allocation sits
        in a locked period the history stays and the reversal lands in the open period (plus an exception)."""
        with self.s.tx() as c:
            key = ev.idempotency_key(tenant, "PaymentReversed", pid, reversal_id)
            if c.execute("SELECT 1 FROM events WHERE tenant_id=? AND idempotency_key=?", (tenant, key)).fetchone():
                return {"already": True, "reversed_allocations": []}
            pay = c.execute("SELECT * FROM payments WHERE tenant_id=? AND payment_id=?", (tenant, pid)).fetchone()
            if pay is None:
                raise KeyError(pid)
            per = period_of(on_date)
            if self._locked(c, tenant, pay["entity_id"], per):
                raise PeriodLocked(f"reversal period {per} is locked")
            live = self._live_allocations(c, tenant, payment_id=pid)
            touched_locked = any(self._locked(c, tenant, pay["entity_id"], a["period"]) for a in live)
            decisions = {a["decision_id"] for a in live if a["decision_id"]}
            for a in live:
                c.execute("INSERT INTO allocation_reversals VALUES(?,?,?,?,?)",
                          (tenant, a["allocation_id"], f"payment reversed: {reason}", per, self.clock.iso()))
                self.s.append_event(c, ev.make("AllocationReversed", tenant, a["allocation_id"],
                                               {"allocation_id": a["allocation_id"], "reason": reason}, actor,
                                               key_parts=(a["allocation_id"], "reversed")))
            self._compensate_adjustments(c, tenant, decisions, per, reason)
            if pay["status"] != "reversed":
                self._transition(c, tenant, pid, "reversed", actor)
            self.s.append_event(c, ev.make("PaymentReversed", tenant, pid, {"payment_id": pid, "reversal_id": reversal_id,
                                                                           "reason": reason}, actor,
                                           key_parts=(pid, reversal_id)))
            self.s.audit(c, tenant, actor, "payment.reverse", pid,
                         {"allocations": [a["allocation_id"] for a in live], "locked_history": touched_locked},
                         self.clock.iso())
        return {"already": False, "reversed_allocations": [a["allocation_id"] for a in live],
                "touched_locked_period": touched_locked}

    def _compensate_adjustments(self, c, tenant, decision_ids, per, reason):
        for did in decision_ids:
            for adj in c.execute("SELECT * FROM adjustments WHERE tenant_id=? AND decision_id=? AND kind<>'reversal_compensation'",
                                 (tenant, did)).fetchall():
                c.execute("INSERT OR IGNORE INTO adjustments VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (tenant, adj["adjustment_id"] + ":rev", adj["invoice_id"], "reversal_compensation",
                           -adj["amount_minor"], adj["currency"], f"undo {adj['kind']}: {reason}", did, per, self.clock.iso()))

    # ---------------- allocations ----------------
    def commit_plan(self, tenant, plan: AllocationPlan, actor: str, on_date, policy_result: dict | None = None) -> dict:
        """Apply a reconciliation plan atomically. Idempotent on plan.decision_id."""
        self._validate_plan_shape(plan)
        with self.s.tx() as c:
            prior = c.execute("SELECT outcome FROM decisions WHERE tenant_id=? AND decision_id=?",
                              (tenant, plan.decision_id)).fetchone()
            if prior and prior["outcome"] == "committed":
                ids = [r[0] for r in c.execute("SELECT allocation_id FROM allocations WHERE tenant_id=? AND decision_id=?",
                                               (tenant, plan.decision_id))]
                return {"decision_id": plan.decision_id, "already": True, "allocation_ids": ids}
            per = period_of(on_date)
            ents = set()
            for table, col, ids in (("payments", "payment_id", plan.payment_ids), ("invoices", "invoice_id", plan.invoice_ids)):
                if ids:
                    ents |= {r[0] for r in c.execute(
                        f"SELECT DISTINCT entity_id FROM {table} WHERE tenant_id=? AND {col} IN ({','.join('?' * len(ids))})",
                        (tenant, *ids))}
            for e in ents:
                if self._locked(c, tenant, e, per):
                    raise PeriodLocked(f"period {per} is locked for {e}")
            now = self.clock.iso()
            for k, a in enumerate(plan.adjustments):
                c.execute("INSERT INTO adjustments VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (tenant, f"{plan.decision_id}:adj{k}", a.invoice_id, a.kind, a.amount_minor,
                           self._inv(c, tenant, a.invoice_id)["currency"], a.reason, plan.decision_id, per, now))
                self.s.append_event(c, ev.make("CreditAdjustmentDetected", tenant, a.invoice_id, {
                    "invoice_id": a.invoice_id, "kind": a.kind, "amount_minor": a.amount_minor, "reason": a.reason},
                    actor, key_parts=(plan.decision_id, k)))
            ids = []
            for k, ln in enumerate(plan.lines):
                aid = f"{plan.decision_id}:a{k}"
                pay, inv = self._pay(c, tenant, ln.payment_id), self._inv(c, tenant, ln.invoice_id)
                if pay is None or inv is None:
                    raise InvariantViolation("unknown payment or invoice")
                if pay["currency"] != inv["currency"]:
                    _check_fx_line(ln, pay["currency"], inv["currency"])
                c.execute("INSERT INTO allocations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (tenant, aid, ln.payment_id, ln.invoice_id, ln.pay_minor, pay["currency"], ln.inv_minor,
                           inv["currency"], ln.fx_rate, plan.decision_id, actor, per, now))
                ids.append(aid)
            c.execute("INSERT OR REPLACE INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (tenant, plan.decision_id, "reconciliation", "committed", json.dumps(plan.payment_ids),
                       json.dumps(plan.invoice_ids), plan.confidence, json.dumps(plan.evidence), plan.explanation,
                       json.dumps(policy_result or {}), actor, None, now))
            self.s.append_event(c, ev.make("ReconciliationConfirmed", tenant, plan.decision_id,
                                           {"decision_id": plan.decision_id, "allocation_ids": ids}, actor,
                                           key_parts=(plan.decision_id,)))
            for iid in plan.invoice_ids:
                open_ = self._open_minor(c, tenant, iid)
                if open_ == 0:
                    self.s.append_event(c, ev.make("InvoiceFullySettled", tenant, iid, {"invoice_id": iid}, actor,
                                                   key_parts=(iid, plan.decision_id)))
                else:
                    self.s.append_event(c, ev.make("InvoicePartiallySettled", tenant, iid,
                                                   {"invoice_id": iid, "open_minor": open_}, actor,
                                                   key_parts=(iid, plan.decision_id)))
            je = self._journal_for(c, tenant, plan, per)
            if je:
                c.execute("INSERT INTO journal_entries VALUES(?,?,?,?,?,?,?,?)",
                          (tenant, je.entry_id, "proposed", json.dumps([ln.__dict__ for ln in je.lines]), je.memo,
                           plan.decision_id, per, now))
                self.s.append_event(c, ev.make("JournalEntryProposed", tenant, je.entry_id,
                                               {"entry_id": je.entry_id, "lines": [ln.__dict__ for ln in je.lines]},
                                               actor, key_parts=(je.entry_id,)))
            self.s.audit(c, tenant, actor, "allocation.commit", plan.decision_id,
                         {"lines": [ln.__dict__ for ln in plan.lines], "adjustments": [a.__dict__ for a in plan.adjustments],
                          "confidence": plan.confidence, "policy": policy_result}, now)
        return {"decision_id": plan.decision_id, "already": False, "allocation_ids": ids}

    def reverse_decision(self, tenant, decision_id, reason, on_date, actor):
        """Human correction of a wrong allocation: reversal rows + compensating adjustments, history kept."""
        with self.s.tx() as c:
            per = period_of(on_date)
            live = [a for a in self._live_allocations(c, tenant) if a["decision_id"] == decision_id]
            for a in live:
                ent = self._pay(c, tenant, a["payment_id"])["entity_id"]
                if self._locked(c, tenant, ent, per):
                    raise PeriodLocked(f"period {per} is locked for {ent}")
            for a in live:
                c.execute("INSERT INTO allocation_reversals VALUES(?,?,?,?,?)", (tenant, a["allocation_id"], reason, per,
                                                                                 self.clock.iso()))
                self.s.append_event(c, ev.make("AllocationReversed", tenant, a["allocation_id"],
                                               {"allocation_id": a["allocation_id"], "reason": reason}, actor,
                                               key_parts=(a["allocation_id"], "reversed")))
            self._compensate_adjustments(c, tenant, {decision_id}, per, reason)
            c.execute("UPDATE decisions SET outcome='reversed' WHERE tenant_id=? AND decision_id=?", (tenant, decision_id))
            self.s.audit(c, tenant, actor, "allocation.reverse", decision_id, {"reason": reason}, self.clock.iso())
        return [a["allocation_id"] for a in live]

    def adjust_invoice(self, tenant, invoice_id, kind, amount_minor, reason, on_date, actor, adjustment_id):
        if kind not in ADJUSTMENT_KINDS:
            raise ValueError(f"unknown adjustment kind {kind}")
        with self.s.tx() as c:
            inv = self._inv(c, tenant, invoice_id)
            if self._locked(c, tenant, inv["entity_id"], period_of(on_date)):
                raise PeriodLocked(period_of(on_date))
            cur = c.execute("INSERT OR IGNORE INTO adjustments VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (tenant, adjustment_id, invoice_id, kind, amount_minor, inv["currency"], reason, None,
                             period_of(on_date), self.clock.iso()))
            if cur.rowcount:
                self.s.audit(c, tenant, actor, "invoice.adjust", invoice_id, {"kind": kind, "amount": amount_minor},
                             self.clock.iso())
            return bool(cur.rowcount)

    def lock_period(self, tenant, entity_id, period, by):
        with self.s.tx() as c:
            c.execute("INSERT OR IGNORE INTO periods VALUES(?,?,?,?,?)", (tenant, entity_id, period, self.clock.iso(), by))
            self.s.audit(c, tenant, by, "period.lock", f"{entity_id}/{period}", {}, self.clock.iso())

    # ---------------- reads ----------------
    def open_minor(self, tenant, invoice_id) -> int:
        return self._open_minor(self.s.conn, tenant, invoice_id)

    def unallocated_minor(self, tenant, payment_id) -> int:
        c = self.s.conn
        pay = self._pay(c, tenant, payment_id)
        used = sum(a["pay_minor"] for a in self._live_allocations(c, tenant, payment_id=payment_id))
        return pay["amount_minor"] - used

    def invoice_state(self, tenant, invoice_id) -> str:
        c = self.s.conn
        inv = self._inv(c, tenant, invoice_id)
        if inv["status"] == "cancelled":
            return "cancelled"
        open_ = self._open_minor(c, tenant, invoice_id)
        alloc = sum(a["inv_minor"] for a in self._live_allocations(c, tenant, invoice_id=invoice_id))
        return "settled" if open_ == 0 else ("partially_settled" if alloc else "open")

    def check_invariants(self, tenant) -> list[str]:
        """Independent re-check of every ledger invariant from raw rows (used by tests and the audit job)."""
        c, bad = self.s.conn, []
        for p in c.execute("SELECT * FROM payments WHERE tenant_id=?", (tenant,)):
            used = sum(a["pay_minor"] for a in self._live_allocations(c, tenant, payment_id=p["payment_id"]))
            if p["amount_minor"] > 0 and used > p["amount_minor"]:
                bad.append(f"payment {p['payment_id']} over-allocated {used} > {p['amount_minor']}")
            if p["status"] == "reversed" and used:
                bad.append(f"reversed payment {p['payment_id']} still allocated {used}")
        for i in c.execute("SELECT * FROM invoices WHERE tenant_id=?", (tenant,)):
            if self._open_minor(c, tenant, i["invoice_id"]) < 0:
                bad.append(f"invoice {i['invoice_id']} over-settled")
        for je in c.execute("SELECT * FROM journal_entries WHERE tenant_id=?", (tenant,)):
            try:
                JournalEntry(je["entry_id"], [JournalLine(**ln) for ln in json.loads(je["lines"])], "").check_balanced()
            except ValueError as e:
                bad.append(str(e))
        return bad

    # ---------------- internals ----------------
    @staticmethod
    def _validate_plan_shape(plan: AllocationPlan):
        if not plan.lines and not plan.adjustments:
            raise PlanRejected("empty plan")
        for ln in plan.lines:
            if ln.pay_minor <= 0 or ln.inv_minor <= 0:
                raise PlanRejected("allocation amounts must be positive")
        for a in plan.adjustments:
            if a.kind not in ADJUSTMENT_KINDS:
                raise PlanRejected(f"unknown adjustment kind {a.kind}")
        pairs = [(ln.payment_id, ln.invoice_id) for ln in plan.lines]
        if len(pairs) != len(set(pairs)):
            raise PlanRejected("duplicate payment/invoice pair in plan")

    @staticmethod
    def _pay(c, tenant, pid):
        return c.execute("SELECT * FROM payments WHERE tenant_id=? AND payment_id=?", (tenant, pid)).fetchone()

    @staticmethod
    def _inv(c, tenant, iid):
        return c.execute("SELECT * FROM invoices WHERE tenant_id=? AND invoice_id=?", (tenant, iid)).fetchone()

    @staticmethod
    def _locked(c, tenant, entity, per) -> bool:
        return c.execute("SELECT 1 FROM periods WHERE tenant_id=? AND entity_id=? AND period=?",
                         (tenant, entity, per)).fetchone() is not None

    @staticmethod
    def _live_allocations(c, tenant, payment_id=None, invoice_id=None):
        sql = ("SELECT a.* FROM allocations a WHERE a.tenant_id=? AND NOT EXISTS (SELECT 1 FROM allocation_reversals r "
               "WHERE r.tenant_id=a.tenant_id AND r.allocation_id=a.allocation_id)")
        args = [tenant]
        if payment_id:
            sql += " AND a.payment_id=?"
            args.append(payment_id)
        if invoice_id:
            sql += " AND a.invoice_id=?"
            args.append(invoice_id)
        return c.execute(sql, args).fetchall()

    def _open_minor(self, c, tenant, iid) -> int:
        inv = self._inv(c, tenant, iid)
        adj = c.execute("SELECT COALESCE(SUM(amount_minor),0) FROM adjustments WHERE tenant_id=? AND invoice_id=?",
                        (tenant, iid)).fetchone()[0]
        alloc = sum(a["inv_minor"] for a in self._live_allocations(c, tenant, invoice_id=iid))
        return inv["amount_minor"] + adj - alloc

    def _journal_for(self, c, tenant, plan: AllocationPlan, per) -> JournalEntry | None:
        """Cash application in the entity's functional currency: Dr unapplied cash, Cr receivable, adjustments to
        their expense/asset accounts, any FX gap to realised FX gain/loss. Balanced by construction and checked."""
        if not plan.lines:
            return None
        ent = c.execute("SELECT e.functional_currency FROM payments p JOIN entities e ON e.tenant_id=p.tenant_id AND "
                        "e.entity_id=p.entity_id WHERE p.tenant_id=? AND p.payment_id=?",
                        (tenant, plan.lines[0].payment_id)).fetchone()
        fc = ent[0] if ent else self._pay(c, tenant, plan.lines[0].payment_id)["currency"]
        lines, ar_by_inv = [], {}
        cash = 0
        for ln in plan.lines:
            if self._pay(c, tenant, ln.payment_id)["currency"] != fc:
                return None       # foreign-currency cash account: out of scope for the proposal (flagged elsewhere)
            cash += ln.pay_minor
            ar_by_inv[ln.invoice_id] = ar_by_inv.get(ln.invoice_id, 0) + ln.pay_minor
        lines.append(JournalLine("1105 unapplied cash", cash, 0, fc))
        acct = {"bank_fee": "6105 bank charges", "gateway_fee": "6110 payment processing fees", "tds": "1310 TDS receivable",
                "discount": "4910 sales discounts", "deduction": "1320 customer deductions (under review)",
                "write_off": "6900 bad debt written off", "fx_difference": "7100 realised FX gain/loss"}
        for a in plan.adjustments:
            inv = self._inv(c, tenant, a.invoice_id)
            if inv["currency"] != fc or a.kind not in acct:
                continue
            lines.append(JournalLine(acct[a.kind], -a.amount_minor if a.amount_minor < 0 else 0,
                                     a.amount_minor if a.amount_minor > 0 else 0, fc))
            ar_by_inv[a.invoice_id] = ar_by_inv.get(a.invoice_id, 0) - a.amount_minor
        for iid, amt in sorted(ar_by_inv.items()):
            if amt > 0:
                lines.append(JournalLine(f"1200 receivables/{iid}", 0, amt, fc))
            elif amt < 0:
                lines.append(JournalLine(f"1200 receivables/{iid}", -amt, 0, fc))
        je = JournalEntry(f"je:{plan.decision_id}", [ln for ln in lines if ln.debit_minor or ln.credit_minor],
                          plan.explanation[:200])
        je.check_balanced()
        return je
