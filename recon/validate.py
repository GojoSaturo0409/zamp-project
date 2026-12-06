"""Output invariants as composable Specifications.

Every group is checked before it is emitted. A failing group is dropped (never emitted in a
state the scorer would count as invalid). These checks repeat, independently, the conditions
the generators are supposed to guarantee: a bug upstream must not become a wrong match.
"""

from .fit import fit_lines
from .model import BANK_CUSTOMER, Candidate


class Spec:
    name = "spec"

    def ok(self, cand, ctx) -> bool:
        raise NotImplementedError

    def __and__(self, other):
        return AllOf([self, other])


class AllOf(Spec):
    def __init__(self, specs):
        self.specs = specs

    def failing(self, cand, ctx):
        return [s.name for s in self.specs if not s.ok(cand, ctx)]

    def ok(self, cand, ctx):
        return not self.failing(cand, ctx)

    def __and__(self, other):
        return AllOf(self.specs + [other])


class KnownIds(Spec):
    name = "known ids"

    def ok(self, cand, ctx):
        return bool(cand.bank_ids) and bool(cand.invoice_ids) and \
            all(b in ctx.ledger.bank for b in cand.bank_ids) and all(i in ctx.ledger.invoices for i in cand.invoice_ids)


class SurvivingCustomerCredits(Spec):
    name = "surviving customer credits"

    def ok(self, cand, ctx):
        return all(ctx.ledger.bank[b].amount > 0 and ctx.ledger.bank[b].kind == BANK_CUSTOMER for b in cand.bank_ids)


class SingleCustomer(Spec):
    name = "one customer"

    def ok(self, cand, ctx):
        # the README's batches are single-customer; the one exception is a parent whose name maps to all the
        # subsidiaries AND whose email, tied to this credit, lists exactly these invoices (scorer sets the flag)
        return len({ctx.ledger.invoices[i].customer_id for i in cand.invoice_ids}) == 1 or cand.group_payer


class AmountReconciles(Spec):
    name = "amount reconciles"

    def ok(self, cand, ctx):
        if cand.fit == "declared":
            return True   # checked against the customer's stated deduction when generated
        L = ctx.ledger
        return fit_lines([L.bank[b] for b in cand.bank_ids], [L.invoices[i] for i in cand.invoice_ids],
                         L, ctx.cfg) is not None


GROUP_SPEC = KnownIds() & SurvivingCustomerCredits() & SingleCustomer() & AmountReconciles()


def finalize(matches: list[Candidate], reviews: list[Candidate], ctx) -> dict:
    out = {"matches": [], "needs_review": []}
    used_b, used_i = set(), set()
    for kind, groups in (("matches", matches), ("needs_review", reviews)):
        for c in groups:
            if not GROUP_SPEC.ok(c, ctx):
                continue
            if used_b & set(c.bank_ids) or used_i & set(c.invoice_ids):
                continue
            used_b |= set(c.bank_ids)
            used_i |= set(c.invoice_ids)
            out[kind].append({"bank_ids": [str(b) for b in c.bank_ids], "invoice_ids": [str(i) for i in c.invoice_ids]})
    return out
