"""Candidate generation: which groups of (bank lines, invoices) could be a settlement?

Generators are Strategies registered in a list; each one proposes groups from one kind of
evidence (a reference in the bank text, a customer's email, a known payer's open invoices,
an unidentified credit's amount, a payment split over two credits). Generators only propose
groups whose amount is explained by a fit rule (or explicitly declared in a claim). Whether a
proposal is *believed* is decided later by the scorer and the assigner.
"""

import bisect
import time
from collections import defaultdict
from datetime import timedelta

from .config import Config
from .fit import amount_fit, expected_inr, fit_lines, max_deduction
from .ledger import Ledger
from .model import BANK_CUSTOMER, BANK_REVERSAL, BANK_REVERSED, BankLine, Candidate, Claim

GENERATORS = []


def generator(fn):
    GENERATORS.append(fn)
    return fn


class MatchContext:
    """Everything generators and the scorer need, built once per run."""

    def __init__(self, ledger: Ledger, cfg: Config, claims: list[Claim]):
        self.ledger, self.cfg = ledger, cfg
        self.deadline = float("inf")       # wall clock; combinatorial generators stop when it passes
        self.claims = [c for c in claims if not c.superseded]
        self.credits = sorted((b for b in ledger.bank.values() if b.amount > 0 and b.kind == BANK_CUSTOMER),
                              key=lambda b: (b.amount, b.txn_id))
        self.credit_amounts = [b.amount for b in self.credits]
        # rail references of money that came back: an email quoting one may be explaining the retry
        self.returned_utrs = {t for b in ledger.bank.values() if b.kind in (BANK_REVERSED, BANK_REVERSAL)
                              for t in b.utr_tokens if len(t) >= 10}
        self.returned_payers = defaultdict(set)     # returned UTR -> identities of the credit that came back
        for b in ledger.bank.values():
            if b.kind == BANK_REVERSED:
                for t in b.utr_tokens:
                    self.returned_payers[t] |= set(b.identity)
        self.claim_links: dict[str, list] = defaultdict(list)   # txn_id -> [(claim, "utr"|"amount")]
        self.claim_lines: dict[int, set] = defaultdict(set)     # id(claim) -> txn_ids it is tied to
        self.claims_by_customer: dict[str, list] = defaultdict(list)
        for c in self.claims:
            for cid in c.customer_ids:
                self.claims_by_customer[cid].append(c)
        self._link_claims()

    # ----- claims <-> bank -----
    def _claim_inr_range(self, c: Claim):
        fee = self.cfg.tol.bank_fee_max_paise
        if c.amount is None:
            return self._net_of_stated_deductions(c, fee)
        tol = c.amount_tolerance
        if c.currency == "INR":
            # a gateway settlement is the stated amount less the gateway fee (checked per line in _link_claims)
            return int(c.amount * (1 - self.cfg.tol.gateway_max_fraction)) - fee, c.amount + tol
        day = c.pay_date or c.email_date
        rates = self.ledger.fx_rates(c.currency, day, 2) if day else []
        if not rates:
            return None
        base = c.amount
        if c.deduction_amounts and c.deduction_currency == c.currency:
            base = min(base, c.amount - sum(c.deduction_amounts))     # "USD 2,000; USD 25 deducted"
        return (int(base * min(rates) * (1 - self.cfg.tol.fx_spread_max_fraction)) - fee,
                int(c.amount * max(rates)) + tol)

    def _net_of_stated_deductions(self, c: Claim, fee: int):
        """No paid figure, but named INR invoices and stated deductions: the payment is total - deductions."""
        if c.status != "paid" or not c.refs or not (c.deduction_amounts or c.deduction_percents) \
                or c.deduction_disputed:
            return None
        invs = [self.ledger.invoices[i] for i in c.refs]
        if any(inv.currency != "INR" for inv in invs):
            return None
        total = sum(inv.amount for inv in invs)
        nets = [total - d for d in c.deduction_amounts] + [int(total * (1 - p / 100)) for p in c.deduction_percents]
        if len(c.deduction_amounts) > 1:
            nets.append(total - sum(c.deduction_amounts))
        nets = [x for x in nets if x > 0]
        return (min(nets) - fee, max(nets) + fee) if nets else None

    def _link_claims(self):
        win = self.cfg.win
        by_tail = defaultdict(list)
        for b in self.credits:
            for t in b.utr_tokens:
                by_tail[t[-6:]].append((t, b))
        for c in self.claims:
            if c.status == "none":
                continue
            linked = set()
            if c.utr and len(c.utr) >= 6:
                for tok, b in by_tail.get(c.utr[-6:], ()):
                    if c.utr == tok or c.utr.endswith(tok) or tok.endswith(c.utr):
                        # a full rail reference identifies the money whoever's name is on the line (parents and
                        # agents pay for customers); a partial/tail match still needs a compatible payer
                        exact = c.utr == tok and len(tok) >= 10
                        if exact or self._customer_ok(b, c):
                            self.claim_links[b.txn_id].append((c, "utr"))
                            self.claim_lines[id(c)].add(b.txn_id)
                            linked.add(b.txn_id)
            if linked:
                continue   # the UTR identifies the payment; an amount match elsewhere is a different payment
            if c.utr and len(c.utr) >= 10 and c.utr not in self.returned_utrs:
                continue   # a full UTR that matches no credit: the credits we have are other transfers
            rng = self._claim_inr_range(c)
            day = c.pay_date or c.email_date
            if not (rng and day):
                continue
            lo, hi = rng
            i, j = bisect.bisect_left(self.credit_amounts, lo), bisect.bisect_right(self.credit_amounts, hi)
            gw_floor = c.amount - c.amount_tolerance - self.cfg.tol.bank_fee_max_paise \
                if (c.amount is not None and c.currency == "INR") else None
            hits = [b for b in self.credits[i:j] if self._customer_ok(b, c)
                    and (gw_floor is None or b.gateway or b.amount >= gw_floor)
                    and -win.claim_before_days <= (b.date - day).days <= win.claim_after_days]
            best = self._best_amount_hit(c, hits, day)
            if best is not None:
                self.claim_links[best.txn_id].append((c, "amount"))
                self.claim_lines[id(c)].add(best.txn_id)

    @staticmethod
    def _best_amount_hit(c: Claim, hits: list, day):
        """A claim describes one payment: link it to the single credit that fits best, or to none.
        Order of preference: payer named as the claimant, amount exactly as stated, closest date."""
        if not hits:
            return None

        def rank(b):
            named = 0 if (b.identity and set(b.identity) & c.customer_ids) else 1
            exact = 0 if c.amount is not None and c.currency == "INR" and abs(b.amount - c.amount) <= c.amount_tolerance else 1
            return named, exact, abs((b.date - day).days)
        ranked = sorted(hits, key=rank)
        if len(ranked) > 1 and rank(ranked[0]) == rank(ranked[1]):
            return None   # two credits fit equally well: the email cannot say which one it describes
        return ranked[0]

    @staticmethod
    def _customer_ok(b: BankLine, c: Claim) -> bool:
        if not b.identity or not c.customer_ids:
            return True
        return bool(set(b.identity) & c.customer_ids)

    # ----- helpers -----
    def pool(self, customer_id: str, b: BankLine):
        w = self.cfg.win
        lo = b.date - timedelta(days=w.candidate_lookback_days)
        hi = b.date + timedelta(days=w.advance_days)
        return [i for i in self.ledger.by_customer.get(customer_id, ()) if i.due_date >= lo and i.invoice_date <= hi]

    def line_customers(self, b: BankLine) -> set:
        cs = set(b.identity)
        cs |= {self.ledger.invoices[i].customer_id for i in b.ref_invoices}
        for c, _ in self.claim_links.get(b.txn_id, ()):
            cs |= c.customer_ids
        return cs

    def make(self, bank_ids, invoice_ids, fit) -> Candidate:
        cust = {self.ledger.invoices[i].customer_id for i in invoice_ids}
        return Candidate(bank_ids=tuple(sorted(bank_ids)), invoice_ids=tuple(sorted(invoice_ids)),
                         customer_id=next(iter(cust)) if len(cust) == 1 else None, fit=fit)


def _declared_fit(ctx: MatchContext, b: BankLine, inv_ids: set, claim: Claim) -> bool:
    """An email names these invoices and explains the received amount with figures that add up:
    paid + stated deductions = invoice total (DD-*), paid = total + stated interest (DD-07), or the same in the
    invoice currency for FX invoices (FX-10). A gateway settlement may additionally be short by the gateway fee
    of the stated paid amount (AM-11). Without a stated paid figure the deductions must explain the credit itself."""
    if not inv_ids:
        return False
    cfg = ctx.cfg
    fee = cfg.tol.bank_fee_max_paise
    invs = [ctx.ledger.invoices[i] for i in inv_ids]
    stated = claim.amount
    if stated is not None:
        if claim.currency == "INR":
            gw_ok = b.gateway and b.amount <= stated <= b.amount / (1 - cfg.tol.gateway_max_fraction) + fee
            if abs(stated - b.amount) > claim.amount_tolerance + fee and not gw_ok:
                return False
    elif b.gateway:
        return False      # an unstated paid figure cannot also absorb an unknown gateway fee
    if any(inv.currency != "INR" for inv in invs) or claim.currency != "INR":
        return _declared_fx_fit(ctx, b, invs, claim)
    paid = stated if stated is not None else b.amount
    exp = expected_inr(invs, b.date, ctx.ledger, cfg)
    if exp is None or exp.fx:
        return False
    total = exp.hi
    if claim.gross_amount is not None and abs(claim.gross_amount - total) > 100:
        return False   # the email's invoice total is not these invoices' total
    if paid > total + fee:
        extra = paid - total
        adds = claim.addition_amounts
        return bool(adds) and (any(abs(a - extra) <= fee for a in adds) or abs(sum(adds) - extra) <= fee)
    short = total - paid
    if short > total * cfg.tol.max_explained_deduction_fraction:
        return False
    if any(abs(d - short) <= fee for d in claim.deduction_amounts):
        return True
    if len(claim.deduction_amounts) > 1 and abs(sum(claim.deduction_amounts) - short) <= fee:
        return True       # several stated deductions (TDS + GST-TDS) that together explain the shortfall
    return any(abs(total * pct / 100 - short) <= max(fee, 100) for pct in claim.deduction_percents)


def _declared_fx_fit(ctx: MatchContext, b: BankLine, invs: list, claim: Claim) -> bool:
    """FX-10: 'Remitted USD 2,000; USD 25 deducted as intermediary charges'. The deduction is in the invoice
    currency; the credit must be the FX value of (total - deduction), within the normal spread."""
    cur = {inv.currency for inv in invs}
    if len(cur) != 1 or claim.currency not in cur or claim.deduction_currency != claim.currency:
        return False
    if not claim.deduction_amounts:
        return False
    total = sum(inv.amount for inv in invs)
    ded = sum(claim.deduction_amounts)
    if ded > total * ctx.cfg.tol.max_explained_deduction_fraction:
        return False
    if claim.amount is not None and claim.amount not in (total, total - ded) \
            and abs(claim.amount - total) > 1 and abs(claim.amount - (total - ded)) > 1:
        return False      # the stated figure is neither the gross nor the net of the stated deduction
    net = total - ded
    rates = ctx.ledger.fx_rates(claim.currency, b.date, ctx.cfg.tol.fx_rate_day_slack)
    if not rates:
        return False
    lo = int(net * min(rates) * (1 - ctx.cfg.tol.fx_spread_max_fraction)) - ctx.cfg.tol.bank_fee_max_paise
    hi = int(net * max(rates) * (1 + ctx.cfg.tol.fx_upper_slack_fraction)) + 1
    return lo <= b.amount <= hi


@generator
def from_description_refs(ctx: MatchContext, b: BankLine):
    refs = set(b.ref_invoices)
    if not refs:
        return
    invs = [ctx.ledger.invoices[i] for i in refs]
    fit = amount_fit(b.amount, invs, b.date, bool(b.gateway), ctx.ledger, ctx.cfg)
    if fit:
        yield ctx.make([b.txn_id], refs, fit)
    else:
        for claim, _ in ctx.claim_links.get(b.txn_id, ()):
            if _declared_fit(ctx, b, refs, claim):
                yield ctx.make([b.txn_id], refs, "declared")
                break


@generator
def from_claims(ctx: MatchContext, b: BankLine):
    for claim, _ in ctx.claim_links.get(b.txn_id, ()):
        refs = claim.refs
        if not refs:
            continue
        invs = [ctx.ledger.invoices[i] for i in refs]
        fit = amount_fit(b.amount, invs, b.date, bool(b.gateway), ctx.ledger, ctx.cfg)
        if fit:
            yield ctx.make([b.txn_id], refs, fit)
        elif _declared_fit(ctx, b, refs, claim):
            yield ctx.make([b.txn_id], refs, "declared")


@generator
def from_listed_batches(ctx: MatchContext, b: BankLine):
    """An email from this payer lists invoices whose total fits this credit: a batch of any size (the
    subset search stops at batch_max_invoices; customers who list 7 invoices are not guessing)."""
    for cid in ctx.line_customers(b):
        for claim in ctx.claims_by_customer.get(cid, ()):
            refs = claim.refs
            if len(refs) < 2 or claim.status not in ("paid",) or \
                    any(ctx.ledger.invoices[i].customer_id != cid for i in refs):
                continue
            day = claim.pay_date or claim.email_date
            if day and not (-ctx.cfg.win.claim_before_days <= (b.date - day).days <= ctx.cfg.win.claim_after_days):
                continue
            invs = [ctx.ledger.invoices[i] for i in refs]
            fit = amount_fit(b.amount, invs, b.date, bool(b.gateway), ctx.ledger, ctx.cfg)
            if fit:
                yield ctx.make([b.txn_id], refs, fit)


@generator
def from_customer_invoices(ctx: MatchContext, b: BankLine):
    """Bounded subset-sum over each candidate payer's open invoices (1..batch_max)."""
    cfg = ctx.cfg
    for cid in ctx.line_customers(b):
        pool = ctx.pool(cid, b)
        if not pool:
            continue
        ranged = []
        for inv in pool:
            e = expected_inr([inv], b.date, ctx.ledger, cfg)
            if e is not None and e.lo - max_deduction(bool(b.gateway), cfg, e.hi) <= b.amount:
                ranged.append((e.lo, e.hi, inv))
        ranged.sort(key=lambda x: x[0])
        if len(ranged) > 28:   # keep the invoices closest to the payment date
            ranged = sorted(ranged, key=lambda x: abs((x[2].due_date - b.date).days))[:28]
            ranged.sort(key=lambda x: x[0])
        target = b.amount
        nodes = [0]
        found = []

        def dfs(start, chosen, lo, hi):
            nodes[0] += 1
            if nodes[0] > cfg.search.max_subset_nodes:
                return
            if chosen and lo - max_deduction(bool(b.gateway), cfg, hi) <= target <= hi:
                found.append(list(chosen))
            if len(chosen) == (1 if time.time() > ctx.deadline else cfg.search.batch_max_invoices):
                return
            for k in range(start, len(ranged)):
                elo, ehi, inv = ranged[k]
                if lo + elo - max_deduction(bool(b.gateway), cfg, hi + ehi) > target:
                    break
                chosen.append(inv)
                dfs(k + 1, chosen, lo + elo, hi + ehi)
                chosen.pop()

        dfs(0, [], 0, 0)
        for invs in found:
            fit = amount_fit(b.amount, invs, b.date, bool(b.gateway), ctx.ledger, cfg)
            if fit:
                yield ctx.make([b.txn_id], [i.invoice_id for i in invs], fit)


@generator
def from_unidentified_amount(ctx: MatchContext, b: BankLine):
    """A credit with no payer, reference or claim: one invoice whose amount explains it."""
    if b.identity or b.ref_invoices or ctx.claim_links.get(b.txn_id):
        return
    cfg, L = ctx.cfg, ctx.ledger
    lo_day = b.date - timedelta(days=cfg.win.candidate_lookback_days)
    hi_day = b.date + timedelta(days=cfg.win.advance_days)
    cands = L.inr_invoices_between(b.amount, b.amount + cfg.tol.bank_fee_max_paise)
    cands += [i for i in L.foreign_invoices]
    for inv in cands:
        if not (inv.due_date >= lo_day and inv.invoice_date <= hi_day):
            continue
        fit = amount_fit(b.amount, [inv], b.date, bool(b.gateway), L, cfg)
        if fit:
            yield ctx.make([b.txn_id], [inv.invoice_id], fit)


def generate_single_line(ctx: MatchContext) -> dict:
    out = {}
    for b in ctx.credits:
        for gen in GENERATORS:
            for cand in gen(ctx, b):
                out.setdefault(cand.key, cand)
    return out


def generate_splits(ctx: MatchContext) -> dict:
    """One invoice paid by two credits within split_max_days. At least one credit must be tied to the
    invoice's customer (by name, reference or claim); the other may be unidentified but never another customer's."""
    cfg, L = ctx.cfg, ctx.ledger
    out = {}
    for b1 in ctx.credits:
        if time.time() > ctx.deadline:
            break
        for cid in ctx.line_customers(b1):
            for inv in ctx.pool(cid, b1):
                e = expected_inr([inv], b1.date, L, cfg)
                if e is None or b1.amount >= e.lo - cfg.tol.bank_fee_max_paise:
                    continue
                if e.fx:
                    # the second part converts at its own day's rate: search the whole split window's rate range
                    rates = L.fx_rates(inv.currency, b1.date, cfg.win.split_max_days + cfg.tol.fx_rate_day_slack)
                    e.lo = int(inv.amount * min(rates) * (1 - cfg.tol.fx_spread_max_fraction))
                    e.hi = int(inv.amount * max(rates)) + 1
                lo, hi = e.lo - max_deduction(False, cfg, e.hi) - b1.amount, e.hi - b1.amount
                i, j = bisect.bisect_left(ctx.credit_amounts, lo), bisect.bisect_right(ctx.credit_amounts, hi)
                for b2 in ctx.credits[i:j]:
                    if b2.txn_id == b1.txn_id or abs((b2.date - b1.date).days) > cfg.win.split_max_days:
                        continue
                    c2 = ctx.line_customers(b2)
                    if c2 and cid not in c2:
                        continue
                    if min(b1.date, b2.date) < inv.invoice_date - timedelta(days=cfg.win.advance_days):
                        continue
                    fit = fit_lines([b1, b2], [inv], L, cfg)
                    if fit:
                        cand = ctx.make([b1.txn_id, b2.txn_id], [inv.invoice_id], fit)
                        out.setdefault(cand.key, cand)
    return out


def generate_named_splits(ctx: MatchContext) -> dict:
    """One invoice paid by three or more credits (up to split_max_lines) within split_max_days.

    Stricter than the two-part rule: EVERY credit must name exactly one customer, the same one, so an
    unidentified or shared-name credit can never be pulled into a multi-part settlement. Credits before the
    invoice date (less advance_days) are excluded. Competition and validation are unchanged downstream."""
    cfg, L = ctx.cfg, ctx.ledger
    k_max = cfg.search.split_max_lines
    out = {}
    if k_max < 3:
        return out
    named = {}
    for b in ctx.credits:
        cs = ctx.line_customers(b)
        if len(cs) == 1 and b.identity and not getattr(b, "identity_ambiguous", False):
            named.setdefault(next(iter(cs)), []).append(b)
    for cid, lines in named.items():
        if len(lines) < 3:
            continue
        lines.sort(key=lambda b: (b.date, b.txn_id))
        invs = {i.invoice_id: i for b in lines for i in ctx.pool(cid, b)}
        for inv in invs.values():
            if time.time() > ctx.deadline:
                return out
            e = expected_inr([inv], inv.due_date, L, cfg)
            if e is None:
                continue
            usable = [b for b in lines if inv.invoice_date - timedelta(days=cfg.win.advance_days) <= b.date
                      <= inv.due_date + timedelta(days=cfg.win.after_due_days + cfg.win.split_max_days)
                      and b.amount < e.lo]
            if len(usable) > 12:
                continue      # too many same-customer part payments to tell apart: leave it to a person
            for k in range(3, k_max + 1):
                for combo in _combinations(usable, k):
                    if (combo[-1].date - combo[0].date).days > cfg.win.split_max_days:
                        continue
                    fit = fit_lines(list(combo), [inv], L, cfg)
                    if fit:
                        cand = ctx.make([b.txn_id for b in combo], [inv.invoice_id], fit)
                        out.setdefault(cand.key, cand)
    return out


def generate_documented_groups(ctx: MatchContext) -> dict:
    """AL-02 / AL-09 / AL-10: several credits pay a set of invoices, and the payer's emails say so - they name the
    invoices and state the transfer amounts. Offered only when
      * every credit in the group equals an amount the emails state (an amount equal to a single named invoice is
        that invoice's figure, not a transfer, and does not count),
      * the credits are this payer's, dated from the first email to ~4 months after the last,
      * exactly ONE subset of such credits adds up to the named invoices' total (any tie -> nothing)."""
    from itertools import combinations
    cfg, L = ctx.cfg, ctx.ledger
    fee = cfg.tol.bank_fee_max_paise
    out = {}
    for cid, claims in ctx.claims_by_customer.items():
        usable = [c for c in claims if c.status in ("paid", "promised") and c.refs and not c.superseded
                  and (c.stated_amounts or c.stated_foreign)
                  and all(L.invoices[i].customer_id == cid for i in c.refs)]
        # connected components of claims that share an invoice
        comps = []
        for c in usable:
            hit = [k for k, comp in enumerate(comps) if any(c.refs & x.refs for x in comp)]
            merged = [c] + [x for k in hit for x in comps[k]]
            comps = [comp for k, comp in enumerate(comps) if k not in hit] + [merged]
        for comp in comps:
            refs = set().union(*(c.refs for c in comp))
            if len(refs) > 12:
                continue
            curs = {L.invoices[i].currency for i in refs}
            if len(curs) != 1:
                continue
            cur = next(iter(curs))
            inv_amounts = {L.invoices[i].amount for i in refs}
            if cur == "INR":
                stated = {a for c in comp for a in c.stated_amounts if a not in inv_amounts}
            else:
                stated = {a for c in comp for a, k in c.stated_foreign if k == cur and a not in inv_amounts}
            if not stated:
                continue
            days = [c.pay_date or c.email_date for c in comp if (c.pay_date or c.email_date)]
            if not days:
                continue
            first, last = min(days) - timedelta(days=cfg.win.claim_before_days), max(days) + timedelta(days=125)
            def as_stated(b):
                """The stated figure this credit is (INR: equal within the fee; FX: that figure converted at the
                credit's own date, within the usual spread and fee), else None."""
                if cur == "INR":
                    hit = [a for a in stated if abs(b.amount - a) <= fee]
                    return hit[0] if len(hit) == 1 else None
                rates = L.fx_rates(cur, b.date, cfg.tol.fx_rate_day_slack)
                if not rates:
                    return None
                hit = [a for a in stated
                       if int(a * min(rates) * (1 - cfg.tol.fx_spread_max_fraction)) - fee <= b.amount
                       <= int(a * max(rates) * (1 + cfg.tol.fx_upper_slack_fraction)) + 1]
                return hit[0] if len(hit) == 1 else None
            mapped = {b.txn_id: as_stated(b) for b in ctx.credits if cid in ctx.line_customers(b)
                      and first <= b.date <= last}
            lines = [b for b in ctx.credits if mapped.get(b.txn_id) is not None]
            if not (2 <= len(lines) <= 14):
                continue
            total = sum(L.invoices[i].amount for i in refs)
            sols = []
            for n in range(2, min(6, len(lines)) + 1):
                for combo in combinations(lines, n):
                    got = sum(b.amount for b in combo) if cur == "INR" else sum(mapped[b.txn_id] for b in combo)
                    if abs(got - total) <= (fee * n if cur == "INR" else 1):
                        sols.append(combo)
                        if len(sols) > 1:
                            break
                if len(sols) > 1:
                    break
            if len(sols) != 1:
                continue
            combo = sols[0]
            fit = "exact" if cur == "INR" and abs(sum(b.amount for b in combo) - total) <= 1 else "declared"
            cand = ctx.make([b.txn_id for b in combo], refs, fit)
            cand.documented = True
            out.setdefault(cand.key, cand)
    return out


def generate_referenced_groups(ctx: MatchContext) -> dict:
    """Three-or-more-part splits and many-to-many groups in which EVERY credit quotes the invoices it pays (by
    invoice number or PO). Credits are joined when they quote a common invoice; each sub-group of 2-6 credits whose
    quoted invoices add up (fit_lines, the same tolerances as everywhere) is offered. Two credits for one invoice are
    left to generate_splits. Nothing is accepted here: the scorer, the assigner and the validators decide."""
    cfg, L = ctx.cfg, ctx.ledger
    strong = {"invno", "po"}
    refs = {}
    for b in ctx.credits:
        r = {i for i, how in b.ref_invoices.items() if how in strong and i in L.invoices}
        if r:
            refs[b.txn_id] = r
    parent = {t: t for t in refs}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_inv = defaultdict(list)
    for t, r in refs.items():
        for i in r:
            by_inv[i].append(t)
    for ts in by_inv.values():
        for t in ts[1:]:
            parent[find(t)] = find(ts[0])
    comps = defaultdict(list)
    for t in refs:
        comps[find(t)].append(t)
    out = {}
    for ts in comps.values():
        if not 2 <= len(ts) <= 6 or time.time() > ctx.deadline:
            continue
        lines = sorted((L.bank[t] for t in ts), key=lambda b: (b.date, b.txn_id))
        for size in range(len(lines), 1, -1):
            for sub in _combinations(lines, size):
                inv_ids = set().union(*(refs[b.txn_id] for b in sub))
                if size == 2 and len(inv_ids) == 1:
                    continue                                   # generate_splits' shape
                invs = [L.invoices[i] for i in sorted(inv_ids)]
                cids = {i.customer_id for i in invs}
                if len(cids) != 1:
                    continue
                cid = next(iter(cids))
                if any(ctx.line_customers(b) and cid not in ctx.line_customers(b) for b in sub):
                    continue
                if (sub[-1].date - sub[0].date).days > cfg.win.split_max_days:
                    continue
                if sub[0].date < min(i.invoice_date for i in invs) - timedelta(days=cfg.win.advance_days):
                    continue
                fit = fit_lines(list(sub), invs, L, cfg)
                if fit:
                    cand = ctx.make([b.txn_id for b in sub], [i.invoice_id for i in invs], fit)
                    out.setdefault(cand.key, cand)
    return out


def _combinations(seq, k):
    from itertools import combinations
    return combinations(seq, k)
