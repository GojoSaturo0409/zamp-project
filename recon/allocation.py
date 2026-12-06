"""Allocation ledger for the engine: what a decided group means in money, slice by slice.

A group (bank lines x invoices) says *which* money settles *which* invoices. This module says *how much* of each
credit goes to each invoice, at which rate, with which adjustment, and checks that it is financially possible:

  propose(cand)   -> Proposal: allocations + adjustments + remainder. Nothing is committed.
  validate(prop)  -> list of violations (independent re-checks, not the generators' own logic)
  commit(prop)    -> idempotent on the proposal id; refuses a proposal with violations
  reverse(txn)    -> unwinds everything a reversed credit paid; its invoices reopen

Allocation order: credits in date order fill invoices in due-date order (oldest first). A foreign-currency invoice
is converted slice by slice at each credit's own date (several FX settlement dates are therefore handled). What is
left over after the invoices are settled is an overpayment (kept as unallocated cash, never silently written off);
what is missing is an adjustment only when the group's fit explains it, otherwise the invoice stays partly open.

Proposals are kept apart from committed state: `committed` holds only validated, committed allocations.
This module is pure (no I/O, no LLM). The platform's persistent ledger (finops/ledger.py) applies the same rules
with a database; this one exists so every engine decision can be inspected and checked as money.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .model import BANK_CUSTOMER, BANK_REVERSED

FIT_ADJUSTMENT = {"fee": "bank_fee", "gateway": "gateway_fee", "fx": "fx_difference", "declared": "declared_deduction",
                  "exact": "rounding"}


@dataclass(frozen=True)
class Allocation:
    source_payment: str          # bank txn_id
    target_invoice: str          # invoice_id
    amount_paise: int            # INR taken from the credit
    currency: str                # the invoice's currency
    invoice_amount_minor: int    # what this slice settles, in the invoice currency
    fx_rate: float | None        # INR per unit on the credit's date (None for INR invoices)
    timestamp: str               # the credit's value date (ISO)
    evidence: tuple = ()


@dataclass(frozen=True)
class Adjustment:
    invoice_id: str
    kind: str                    # bank_fee | gateway_fee | fx_difference | declared_deduction | rounding | debit_note
    amount_minor: int            # invoice currency; negative reduces what the customer owes
    reason: str


@dataclass
class Proposal:
    proposal_id: str
    bank_ids: tuple
    invoice_ids: tuple
    customer_id: str | None
    decision: str                                    # match | review
    allocations: list = field(default_factory=list)
    adjustments: list = field(default_factory=list)
    unallocated_paise: int = 0                       # overpayment kept on account
    open_after_minor: dict = field(default_factory=dict)   # invoice_id -> still owed after this proposal
    status: str = "proposed"                         # proposed | valid | invalid | committed | reversed
    violations: list = field(default_factory=list)
    probability: float = 0.0
    evidence: tuple = ()


def proposal_id(bank_ids, invoice_ids) -> str:
    raw = "|".join(sorted(map(str, bank_ids))) + "#" + "|".join(sorted(map(str, invoice_ids)))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


class AllocationBook:
    def __init__(self, ledger, cfg):
        self.L, self.cfg = ledger, cfg
        self.committed: dict[str, Proposal] = {}
        self.proposals: dict[str, Proposal] = {}
        self.unallocated: list[dict] = []

    # ------------------------------------------------------------------ state
    def paid_from(self, txn_id) -> int:
        return sum(a.amount_paise for p in self.committed.values() if p.status == "committed"
                   for a in p.allocations if a.source_payment == txn_id)

    def settled(self, invoice_id) -> int:
        """Minor units of the invoice settled by committed allocations and adjustments."""
        s = 0
        for p in self.committed.values():
            if p.status != "committed":
                continue
            s += sum(a.invoice_amount_minor for a in p.allocations if a.target_invoice == invoice_id)
            s -= sum(a.amount_minor for a in p.adjustments if a.invoice_id == invoice_id)
        return s

    def open_minor(self, invoice_id) -> int:
        return self.L.invoices[invoice_id].amount - self.settled(invoice_id)

    # ------------------------------------------------------------------ propose
    def _rate(self, inv, day):
        rates = self.L.fx_rates(inv.currency, day, self.cfg.tol.fx_rate_day_slack)
        return rates[len(rates) // 2] if rates else None

    def propose(self, cand, decision="match") -> Proposal:
        L = self.L
        lines = sorted((L.bank[b] for b in cand.bank_ids), key=lambda b: (b.date, b.txn_id))
        invs = sorted((L.invoices[i] for i in cand.invoice_ids), key=lambda i: (i.due_date, i.invoice_id))
        prop = Proposal(proposal_id(cand.bank_ids, cand.invoice_ids), tuple(cand.bank_ids), tuple(cand.invoice_ids),
                        cand.customer_id, decision, probability=round(cand.p, 4), evidence=tuple(cand.evidence))
        need = {i.invoice_id: max(0, self.open_minor(i.invoice_id)) for i in invs}
        left = {b.txn_id: max(0, b.amount - self.paid_from(b.txn_id)) for b in lines}
        for b in lines:
            for inv in invs:
                if left[b.txn_id] <= 0:
                    break
                if need[inv.invoice_id] <= 0:
                    continue
                if inv.currency == "INR":
                    take = min(left[b.txn_id], need[inv.invoice_id])
                    prop.allocations.append(Allocation(b.txn_id, inv.invoice_id, take, "INR", take, None,
                                                       b.date.isoformat(), tuple(cand.evidence)))
                    left[b.txn_id] -= take
                    need[inv.invoice_id] -= take
                    continue
                rate = self._rate(inv, b.date)
                if rate is None:
                    prop.violations.append(f"no {inv.currency} rate near {b.date}")
                    continue
                want_inr = int(round(need[inv.invoice_id] * rate))
                take = min(left[b.txn_id], want_inr)
                settles = need[inv.invoice_id] if take == want_inr else int(take / rate)
                prop.allocations.append(Allocation(b.txn_id, inv.invoice_id, take, inv.currency, settles, rate,
                                                   b.date.isoformat(), tuple(cand.evidence)))
                left[b.txn_id] -= take
                need[inv.invoice_id] -= settles
        remainder = sum(left.values())
        short = {k: v for k, v in need.items() if v > 0}
        if short:
            kind = FIT_ADJUSTMENT.get(cand.fit, "unexplained")
            for iid, v in short.items():
                if cand.fit == "exact" and v > 100:
                    kind = "unexplained"
                prop.adjustments.append(Adjustment(iid, kind, -v, f"{cand.fit} fit: {v} minor units not received"))
        if remainder > 0 and cand.fit == "declared" and any("interest" in e or "on top" in e for e in cand.evidence):
            prop.adjustments.append(Adjustment(invs[-1].invoice_id, "debit_note", remainder,
                                               "customer added interest / charges on top"))
            prop.allocations.append(Allocation(lines[-1].txn_id, invs[-1].invoice_id, remainder, "INR", remainder,
                                               None, lines[-1].date.isoformat(), ("debit note",)))
            remainder = 0
        prop.unallocated_paise = remainder
        prop.open_after_minor = {i.invoice_id: 0 for i in invs}
        self.proposals[prop.proposal_id] = prop
        return prop

    # ------------------------------------------------------------------ validate
    def validate(self, prop: Proposal, group_payer=False) -> list[str]:
        L, cfg, bad = self.L, self.cfg, list(prop.violations)
        if prop.proposal_id in self.committed and self.committed[prop.proposal_id].status == "committed":
            return bad                                  # idempotent: the same decision again is not a duplicate
        # 1. no over-allocation (per credit, per invoice)
        per_pay, per_inv = {}, {}
        for a in prop.allocations:
            per_pay[a.source_payment] = per_pay.get(a.source_payment, 0) + a.amount_paise
            per_inv[a.target_invoice] = per_inv.get(a.target_invoice, 0) + a.invoice_amount_minor
            if a.amount_paise <= 0 or a.invoice_amount_minor <= 0:
                bad.append(f"non-positive slice {a.source_payment}->{a.target_invoice}")
        for t, v in per_pay.items():
            if v + self.paid_from(t) > L.bank[t].amount:
                bad.append(f"credit {t} over-allocated")
        adj = {}
        for x in prop.adjustments:
            adj[x.invoice_id] = adj.get(x.invoice_id, 0) + x.amount_minor
        for i, v in per_inv.items():
            if v - adj.get(i, 0) > self.open_minor(i) + 1:
                bad.append(f"invoice {i} over-settled")
        # 2. no duplicate settlement
        for i in prop.invoice_ids:
            if self.open_minor(i) <= 0:
                bad.append(f"invoice {i} already settled")
        for t in prop.bank_ids:
            if self.paid_from(t) >= L.bank[t].amount:
                bad.append(f"credit {t} already fully used")
        # 3. customer relationship
        custs = {L.invoices[i].customer_id for i in prop.invoice_ids}
        if len(custs) > 1 and not group_payer:
            bad.append("invoices of several customers")
        for t in prop.bank_ids:
            ids = set(L.bank[t].identity)
            if ids and not (ids & custs) and not group_payer and not L.bank[t].identity_ambiguous:
                bad.append(f"credit {t} names another customer")
        # 4. unsupported deductions
        for x in prop.adjustments:
            if x.kind == "unexplained":
                bad.append(f"unexplained shortfall on {x.invoice_id}")
            elif x.kind == "bank_fee" and -x.amount_minor > cfg.tol.bank_fee_max_paise * max(1, len(prop.bank_ids)):
                bad.append(f"bank fee above tolerance on {x.invoice_id}")
            elif x.kind == "gateway_fee":
                inv = L.invoices[x.invoice_id]
                if -x.amount_minor > inv.amount * cfg.tol.gateway_max_fraction + cfg.tol.bank_fee_max_paise:
                    bad.append(f"gateway fee above tolerance on {x.invoice_id}")
            elif x.kind == "declared_deduction":
                inv = L.invoices[x.invoice_id]
                total = sum(L.invoices[i].amount for i in prop.invoice_ids if L.invoices[i].currency == inv.currency)
                if -x.amount_minor > total * cfg.tol.max_explained_deduction_fraction + 1:
                    bad.append(f"declared deduction above {cfg.tol.max_explained_deduction_fraction:.0%}")
        # 5. reversal behaviour
        for t in prop.bank_ids:
            b = L.bank[t]
            if b.kind != BANK_CUSTOMER or b.amount <= 0:
                bad.append(f"credit {t} is not a surviving customer credit ({b.kind})")
        # 6. currency conversion
        for a in prop.allocations:
            if a.fx_rate is not None:
                inv = L.invoices[a.target_invoice]
                day = L.bank[a.source_payment].date
                rates = L.fx_rates(inv.currency, day, cfg.tol.fx_rate_day_slack)
                if not rates or not (min(rates) * (1 - cfg.tol.fx_spread_max_fraction) * 0.999 <= a.fx_rate <= max(rates) * 1.001):
                    bad.append(f"rate {a.fx_rate} for {a.target_invoice} outside the {day} market range")
        prop.violations = sorted(set(bad))
        prop.status = "invalid" if prop.violations else "valid"
        return prop.violations

    # ------------------------------------------------------------------ commit / reverse
    def commit(self, prop: Proposal, group_payer=False) -> bool:
        prior = self.committed.get(prop.proposal_id)
        if prior is not None and prior.status == "committed":
            return True                                         # idempotent
        if self.validate(prop, group_payer):
            return False
        prop.status = "committed"
        self.committed[prop.proposal_id] = prop
        for i in prop.invoice_ids:
            prop.open_after_minor[i] = self.open_minor(i)
        return True

    def reverse(self, txn_id, reason="credit reversed") -> list[str]:
        undone = []
        for p in self.committed.values():
            if p.status == "committed" and txn_id in p.bank_ids:
                p.status = "reversed"
                p.violations.append(reason)
                undone.append(p.proposal_id)
        return undone

    # ------------------------------------------------------------------ unallocated money
    def classify_unallocated(self, emitted_bank: set):
        """Every surviving customer credit that no committed proposal uses, and every overpayment remainder.
        Advance: the payer is identified but has no open invoice issued before the credit. Unidentified: no payer."""
        L, out = self.L, []
        for b in L.bank.values():
            if b.amount <= 0 or b.kind not in (BANK_CUSTOMER, BANK_REVERSED):
                continue
            if b.kind == BANK_REVERSED:
                continue
            used = self.paid_from(b.txn_id)
            if used >= b.amount:
                continue
            rest = b.amount - used
            if used > 0:
                kind = "overpayment"
            elif b.txn_id in emitted_bank:
                kind = "pending_review"
            elif b.identity and not b.identity_ambiguous:
                cids = set(b.identity)
                open_before = [i for i in L.invoices.values() if i.customer_id in cids and i.invoice_date <= b.date
                               and self.open_minor(i.invoice_id) > 0]
                kind = "possible_advance" if not open_before else "identified_unmatched"
            else:
                kind = "unidentified"
            out.append({"txn_id": b.txn_id, "date": b.date.isoformat(), "unallocated_paise": rest, "kind": kind,
                        "customers": sorted(b.identity), "suspect": b.suspect})
        self.unallocated = out
        return out

    def report(self) -> dict:
        def p2d(p):
            return {"proposal_id": p.proposal_id, "bank_ids": list(p.bank_ids), "invoice_ids": list(p.invoice_ids),
                    "customer_id": p.customer_id, "decision": p.decision, "status": p.status,
                    "probability": p.probability, "unallocated_paise": p.unallocated_paise,
                    "violations": p.violations, "evidence": list(p.evidence),
                    "allocations": [a.__dict__ | {"evidence": list(a.evidence)} for a in p.allocations],
                    "adjustments": [a.__dict__ for a in p.adjustments], "open_after_minor": p.open_after_minor}
        return {"committed": [p2d(p) for p in self.committed.values()],
                "proposed_only": [p2d(p) for k, p in self.proposals.items() if k not in self.committed],
                "unallocated": self.unallocated}
