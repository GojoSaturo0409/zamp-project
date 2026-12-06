"""Global assignment: turn scored candidates into disjoint matches and review groups.

Probability of a candidate = its share of the competition on its scarcest resource:
    p = e^l / (e^null + sum of e^l' over candidates sharing a bank line)   (and the same per invoice; take the min)
so a perfect fit with an equally good rival gets about half the belief, and a unique fit keeps
most of it. Matches are committed in rounds: once a confident group takes a bank line or an
invoice, rivals for them disappear and the remaining candidates are re-evaluated (this is how
"the other 70,800 credit belongs to the other invoice" is learned). A committed group is
never revisited, so each round can only remove competition, never add it.
"""

import math
from collections import defaultdict

from .decision import DecisionPolicy
from .model import Candidate


def _probabilities(cands: list[Candidate], null_logit: float, suspect: set):
    by_bank, by_inv = defaultdict(float), defaultdict(float)
    for c in cands:
        e = math.exp(c.logit)
        for b in c.bank_ids:
            by_bank[b] += e
        for i in c.invoice_ids:
            by_inv[i] += e
    n = math.exp(null_logit)
    cnt_b, cnt_i = defaultdict(int), defaultdict(int)
    for c in cands:
        for b in c.bank_ids:
            cnt_b[b] += 1
        for i in c.invoice_ids:
            cnt_i[i] += 1
    for c in cands:
        e = math.exp(c.logit)
        denom = max(max(by_bank[b] for b in c.bank_ids), max(by_inv[i] for i in c.invoice_ids)) + n
        c.p = e / denom
        c.p_model = c.p
        c.rivals = max(max(cnt_b[b] for b in c.bank_ids), max(cnt_i[i] for i in c.invoice_ids)) - 1
        if suspect & set(c.bank_ids) or c.contradicted:
            c.p = min(c.p, 0.5)   # possibly bounced or duplicated money: a person must look


def assign(cands: list[Candidate], policy: DecisionPolicy, null_logit: float, suspect: set):
    active = list(cands)
    matches: list[Candidate] = []
    used_b, used_i = set(), set()
    thr = policy.match_threshold
    while active:
        _probabilities(active, null_logit, suspect)
        accepted = []
        rb, ri = set(), set()
        for c in sorted(active, key=lambda c: (-c.p, -c.logit, c.bank_ids, c.invoice_ids)):
            if c.p < thr:
                break
            if rb & set(c.bank_ids) or ri & set(c.invoice_ids):
                continue
            accepted.append(c)
            rb |= set(c.bank_ids)
            ri |= set(c.invoice_ids)
        if not accepted:
            break
        matches += accepted
        used_b |= rb
        used_i |= ri
        active = [c for c in active if not (used_b & set(c.bank_ids)) and not (used_i & set(c.invoice_ids))]

    _probabilities(active, null_logit, suspect)
    reviews: list[Candidate] = []
    for c in sorted(active, key=lambda c: (-c.p, -c.logit, c.bank_ids, c.invoice_ids)):
        if policy.action(c.p) == "skip":
            continue
        if used_b & set(c.bank_ids) or used_i & set(c.invoice_ids):
            continue
        reviews.append(c)
        used_b |= set(c.bank_ids)
        used_i |= set(c.invoice_ids)
    return matches, reviews
