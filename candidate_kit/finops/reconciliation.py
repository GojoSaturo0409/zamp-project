"""Reconciliation service: the Kestrel engine (recon/) behind a port, turned into allocation plans.

recon/ is unchanged and stateless; this service feeds it the *open* state of the ledger (unallocated
payments, open invoices, verified learned aliases), takes its groups and probabilities, plans the exact
money movement for each group, asks the policy engine, and either commits (autonomous) or opens an
exception with the plan as the recommended resolution. Re-running is idempotent: decision ids are a
hash of the group, and already-allocated items are not exported again.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import sys
import tempfile
from datetime import date

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if KIT not in sys.path:
    sys.path.insert(0, KIT)

from recon.pipeline import build_and_run  # noqa: E402

from .domain import AdjustmentLine, AllocationLine, AllocationPlan  # noqa: E402
from .ledger import LedgerService, PeriodLocked  # noqa: E402
from .money import Money  # noqa: E402
from .policy import PolicyEngine, Principal  # noqa: E402
from .store import InvariantViolation  # noqa: E402

ENGINE_VERSION = "recon-2026.12"
RECONCILER = Principal("system:reconciler", "system", "", frozenset({"reconcile"}))
FIT_ADJUSTMENT = {"fee": "bank_fee", "gateway": "gateway_fee", "declared": "deduction", "exact": "write_off",
                  "fx": "fx_difference"}


def decision_id(bank_ids, invoice_ids) -> str:
    h = hashlib.sha256(json.dumps([sorted(bank_ids), sorted(invoice_ids), ENGINE_VERSION]).encode()).hexdigest()[:20]
    return f"rec:{h}"


def _dec(minor: int, ccy: str) -> str:
    return str(Money(minor, ccy).to_decimal())


class ReconciliationService:
    def __init__(self, ledger: LedgerService, policy: PolicyEngine, exceptions, memory=None, obs=None):
        self.ledger, self.s, self.policy = ledger, ledger.s, policy
        self.exceptions, self.memory, self.obs = exceptions, memory, obs

    # ---------- port: ledger state -> engine input ----------
    def export(self, tenant, folder, entity_id=None) -> dict:
        os.makedirs(os.path.join(folder, "remittances"), exist_ok=True)
        s = self.s
        learned = self.memory.verified_aliases(tenant) if self.memory else {}
        with open(os.path.join(folder, "customers.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["customer_id", "legal_name", "known_aliases", "notes"])
            for r in s.q("SELECT * FROM customers WHERE tenant_id=? ORDER BY customer_id", tenant):
                aliases = sorted(set(json.loads(r["aliases"])) | set(learned.get(r["customer_id"], [])))
                w.writerow([r["customer_id"], r["legal_name"], "; ".join(aliases), r["notes"] or ""])
        n_inv = 0
        with open(os.path.join(folder, "invoices.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["invoice_id", "customer_id", "invoice_no", "po_number", "description", "amount", "currency",
                        "invoice_date", "due_date"])
            for r in s.q("SELECT * FROM invoices WHERE tenant_id=? AND status='open' ORDER BY invoice_id", tenant):
                open_ = self.ledger.open_minor(tenant, r["invoice_id"])
                if open_ <= 0:
                    continue
                w.writerow([r["invoice_id"], r["customer_id"], r["invoice_no"], r["po_number"], r["description"],
                            _dec(open_, r["currency"]), r["currency"], r["issue_date"], r["due_date"]])
                n_inv += 1
        n_pay, skipped = 0, []
        with open(os.path.join(folder, "bank.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["txn_id", "date", "description", "amount_inr"])
            for r in s.q("SELECT * FROM payments WHERE tenant_id=? AND status='booked' ORDER BY value_date, payment_id", tenant):
                if r["currency"] != "INR":
                    skipped.append(r["payment_id"])       # the engine reconciles the INR account; others -> exception
                    continue
                amount = r["amount_minor"]
                if amount > 0:
                    amount = self.ledger.unallocated_minor(tenant, r["payment_id"])
                    if amount <= 0:
                        continue                          # fully applied
                    # a partly applied payment (e.g. overpayment) offers its remainder for the next match
                parts = []
                for t in (r["payer_text"], r["reference"], r["remittance"]):
                    t = " ".join((t or "").split())
                    if t and t not in " ".join(parts):
                        parts.append(t)
                desc = " ".join(parts)
                w.writerow([r["payment_id"], r["value_date"], desc, _dec(amount, "INR")])
                n_pay += 1
        with open(os.path.join(folder, "fx_rates.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["date", "currency", "inr_per_unit"])
            for r in s.q("SELECT * FROM fx_rates WHERE tenant_id=? AND quote='INR' ORDER BY day, currency", tenant):
                w.writerow([r["day"], r["currency"], r["rate"]])
        for r in s.q("SELECT name, content FROM documents WHERE tenant_id=?", tenant):
            name = os.path.basename(r["name"] or "")
            if name and not name.startswith("."):
                with open(os.path.join(folder, "remittances", name), "wb") as f:
                    f.write(r["content"])
        return {"invoices": n_inv, "payments": n_pay, "non_inr_payments": skipped}

    # ---------- planning: a group -> exact money movement ----------
    def plan(self, tenant, bank_ids, invoice_ids, fit, p, evidence) -> tuple[AllocationPlan | None, dict]:
        s = self.s
        pays = sorted((s.q1("SELECT * FROM payments WHERE tenant_id=? AND payment_id=?", tenant, b) for b in bank_ids),
                      key=lambda r: (r["value_date"], r["payment_id"]))
        invs = sorted((s.q1("SELECT * FROM invoices WHERE tenant_id=? AND invoice_id=?", tenant, i) for i in invoice_ids),
                      key=lambda r: (r["due_date"] or "", r["invoice_id"]))
        meta = {"customer_id": invs[0]["customer_id"] if invs and invs[0] else None}
        if any(r is None for r in pays + invs) or any(r["amount_minor"] <= 0 for r in pays):
            return None, {**meta, "problem": "unknown or non-credit item"}
        pay_ccys = {r["currency"] for r in pays}
        if len(pay_ccys) != 1:
            return None, {**meta, "problem": "payments in several currencies"}
        pccy = pay_ccys.pop()
        meta["currency"] = pccy
        inv_ccys = {r["currency"] for r in invs}
        # only unallocated cash is available (a partly applied payment offers its remainder)
        avail = [(r["payment_id"], self.ledger.unallocated_minor(tenant, r["payment_id"])) for r in pays]
        if any(a <= 0 for _, a in avail):
            return None, {**meta, "problem": "payment has no unallocated cash"}
        pay_total = sum(a for _, a in avail)
        opens = {r["invoice_id"]: self.ledger.open_minor(tenant, r["invoice_id"]) for r in invs}
        if any(v <= 0 for v in opens.values()):
            return None, {**meta, "problem": "invoice not open"}
        did = decision_id(bank_ids, invoice_ids)
        explanation = explain(bank_ids, invoice_ids, fit, p, evidence)
        if inv_ccys == {pccy}:
            inv_total = sum(opens.values())
            shortfall = inv_total - pay_total
            adjustments = []
            if shortfall > 0:
                kind = FIT_ADJUSTMENT.get(fit, "deduction")
                adjustments.append(AdjustmentLine(invs[-1]["invoice_id"], kind, -shortfall,
                                                  f"{fit} fit: received {_dec(pay_total, pccy)} for {_dec(inv_total, pccy)}"))
            targets = [(r["invoice_id"], opens[r["invoice_id"]] - (shortfall if shortfall > 0 and r is invs[-1] else 0))
                       for r in invs]
            lines = [AllocationLine(pid, iid, amt, amt) for pid, iid, amt in _waterfall(avail, targets)]
            meta.update(amount_minor=pay_total, invoice_total_minor=inv_total, invoice_currency=pccy,
                        unapplied_remainder_minor=max(0, -shortfall))
            return AllocationPlan(did, lines, adjustments, p, explanation, evidence), meta
        if len(inv_ccys) == 1:
            iccy = inv_ccys.pop()
            rate = self._rate(tenant, iccy, pays[-1]["value_date"], quote=pccy)
            if rate is None:
                return None, {**meta, "problem": f"no {iccy}/{pccy} rate near {pays[-1]['value_date']}"}
            expected = [Money(opens[r["invoice_id"]], iccy).convert(rate, pccy).minor for r in invs]
            # one waterfall over all invoices with one shared pool of cash (each invoice's share of what arrived)
            shares = [m.minor for m in Money(pay_total, pccy).allocate(expected)]
            raw = _waterfall(avail, [(r["invoice_id"], sh) for r, sh in zip(invs, shares)])
            lines = []
            for r, sh in zip(invs, shares):
                mine = [(pid, amt) for pid, iid, amt in raw if iid == r["invoice_id"]]
                parts = Money(opens[r["invoice_id"]], iccy).allocate([amt for _, amt in mine]) if mine else []
                lines += [AllocationLine(pid, r["invoice_id"], amt, ip.minor, str(rate))
                          for (pid, amt), ip in zip(mine, parts) if amt > 0 and ip.minor > 0]
            fx_gap = sum(expected) - pay_total            # >0: less local currency arrived than the invoices are worth
            meta.update(amount_minor=pay_total, invoice_total_minor=sum(expected), invoice_currency=iccy,
                        unapplied_remainder_minor=0, fx_gap_minor=fx_gap)
            return AllocationPlan(did, lines, [], p, explanation, evidence), meta
        return None, {**meta, "problem": "mixed invoice currencies in one group"}

    def _rate(self, tenant, ccy, day, quote="INR"):
        r = self.s.q1("SELECT rate FROM fx_rates WHERE tenant_id=? AND currency=? AND quote=? AND day<=? "
                      "ORDER BY day DESC LIMIT 1", tenant, ccy, quote, day)
        return r["rate"] if r else None

    # ---------- the run ----------
    def run(self, tenant, prices=None, llm=None, on_date=None) -> dict:
        folder = tempfile.mkdtemp(prefix="finops_recon_")
        stats = {"committed": 0, "already": 0, "exceptions": 0, "blocked": 0}
        try:
            exp = self.export(tenant, folder)
            ctx = build_and_run(folder, prices or {}, llm)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        by_key = {c.key: c for c in ctx.candidates}
        grouped = set()
        for kind in ("matches", "needs_review"):
            for g in ctx.result[kind]:
                b, i = g["bank_ids"], g["invoice_ids"]
                grouped.update(b)
                cand = by_key.get((frozenset(b), frozenset(i)))
                p = cand.p if cand else 0.0
                plan, meta = self.plan(tenant, b, i, cand.fit if cand else "exact", p, cand.evidence if cand else [])
                suspect = any(ctx.ledger.bank[x].suspect for x in b if x in ctx.ledger.bank)
                if plan is None:
                    self.exceptions.open(tenant, "unplannable_group", f"group:{'+'.join(sorted(b))}", b, i, meta.get("amount_minor"),
                                         "INR", meta.get("problem", "cannot plan"), [], None, 0.5)
                    stats["exceptions"] += 1
                    continue
                pctx = {**meta, "confidence": p, "suspect": suspect, "tenant_id": tenant,
                        "adjustments": [a.__dict__ for a in plan.adjustments]}
                verdict = self.policy.evaluate(RECONCILER.__class__(RECONCILER.id, "system", tenant, RECONCILER.roles),
                                               "commit_allocation", pctx)
                if kind == "matches" and verdict.allowed:
                    try:
                        when = on_date or max(self.s.q1("SELECT value_date FROM payments WHERE tenant_id=? AND payment_id=?",
                                                        tenant, x)["value_date"] for x in b)
                        res = self.ledger.commit_plan(tenant, plan, RECONCILER.id, when, verdict.as_dict())
                        stats["already" if res["already"] else "committed"] += 1
                        if self.obs:
                            self.obs.metrics.inc("allocations_committed")
                        continue
                    except (InvariantViolation, PeriodLocked) as e:
                        verdict.reasons.append(f"ledger refused: {e}")
                        stats["blocked"] += 1
                why = "engine marked ambiguous" if kind == "needs_review" else "; ".join(verdict.reasons)
                self.exceptions.open(tenant, "ambiguous_allocation" if kind == "needs_review" else "approval_required",
                                     f"group:{'+'.join(sorted(b))}", b, i, plan.lines and sum(ln.pay_minor for ln in plan.lines),
                                     "INR", why, plan.evidence, plan, p)
                stats["exceptions"] += 1
        for txn_id, line in ctx.ledger.bank.items():
            if txn_id in grouped or line.amount <= 0:
                continue
            kind = {"reversed": "possible_reversal", "duplicate": "possible_duplicate", "non_customer": "non_customer_credit"}.get(
                line.kind, "unapplied_cash")
            if line.suspect and kind == "unapplied_cash":
                kind = "possible_reversal"
            alts = sorted((c for c in ctx.candidates if txn_id in c.bank_ids), key=lambda c: -c.p)[:3]
            self.exceptions.open(tenant, kind, f"payment:{txn_id}", [txn_id], [], line.amount, "INR",
                                 f"{kind.replace('_', ' ')}: {line.description}",
                                 [{"candidate": list(c.invoice_ids), "p": round(c.p, 3), "evidence": c.evidence} for c in alts],
                                 None, alts[0].p if alts else 0.0)
            stats["exceptions"] += 1
        for pid in exp["non_inr_payments"]:
            self.exceptions.open(tenant, "unsupported_account_currency", f"payment:{pid}", [pid], [], None, None,
                                 "payment on a non-INR account: engine does not reconcile it yet", [], None, 0.0)
        stats["engine_timings"] = ctx.timings
        stats["exported"] = {k: (len(v) if isinstance(v, list) else v) for k, v in exp.items()}
        return stats


def _waterfall(pays, targets):
    """Consume payments in order against invoice targets. Returns (payment_id, invoice_id, amount) lines whose
    per-invoice sums equal the targets (as far as cash allows) and per-payment sums never exceed the payment."""
    out, pi, left = [], 0, [a for _, a in pays]
    for iid, need in targets:
        while need > 0 and pi < len(pays):
            take = min(need, left[pi])
            if take > 0:
                out.append((pays[pi][0], iid, take))
                need -= take
                left[pi] -= take
            if left[pi] == 0:
                pi += 1
    return out


def _rebalance_fx(lines, pays):
    """FX invoices are planned per invoice; merge them so no payment is used beyond its amount."""
    used = {}
    out = []
    cap = {p["payment_id"]: p["amount_minor"] for p in pays}
    for ln in lines:
        room = cap[ln.payment_id] - used.get(ln.payment_id, 0)
        if room <= 0:
            continue
        amt = min(room, ln.pay_minor)
        used[ln.payment_id] = used.get(ln.payment_id, 0) + amt
        out.append(AllocationLine(ln.payment_id, ln.invoice_id, amt, ln.inv_minor, ln.fx_rate))
    merged = {}
    for ln in out:
        k = (ln.payment_id, ln.invoice_id)
        if k in merged:
            m = merged[k]
            merged[k] = AllocationLine(m.payment_id, m.invoice_id, m.pay_minor + ln.pay_minor, m.inv_minor + ln.inv_minor,
                                       m.fx_rate)
        else:
            merged[k] = ln
    return list(merged.values())


def explain(bank_ids, invoice_ids, fit, p, evidence) -> str:
    """Structured, concise decision explanation (evidence and rules, not a chain of thought)."""
    fit_text = {"exact": "the credit equals the invoice total exactly",
                "fee": "the credit equals the invoice total less a bank charge within tolerance",
                "fx": "the credit equals the foreign-currency total at a published rate within the spread",
                "gateway": "the credit equals the total less a gateway fee within tolerance",
                "declared": "the shortfall equals a deduction stated, with figures, by the customer"}.get(fit, fit)
    ev = "; ".join(str(e) for e in evidence) if evidence else "none recorded"
    return (f"Payment(s) {', '.join(bank_ids)} -> invoice(s) {', '.join(invoice_ids)}: {fit_text}. "
            f"Evidence: {ev}. Probability {p:.3f} after competing allocations for the same credit and invoices.")
