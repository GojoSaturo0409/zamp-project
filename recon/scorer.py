"""Evidence scoring: each candidate gets a log-odds score from independent pieces of evidence.

The score says how well the evidence supports the group on its own. How *believable* it is
also depends on the competition (other groups wanting the same bank line or invoices); the
assigner turns scores into probabilities with that competition in mind.
"""

from datetime import timedelta

from .candidates import MatchContext
from .model import Candidate, Claim


def _claim_score(cand: Candidate, claim: Claim, link: str | None, ctx: MatchContext) -> tuple[float, str]:
    w = ctx.cfg.w
    invs = set(cand.invoice_ids)
    s, why = 0.0, []
    if link == "utr":
        s += w.claim_utr
        why.append("UTR in email")
    elif link == "amount":
        s += w.claim_amount
        why.append("email amount")
    if claim.status == "not_invoice":
        return (w.claim_ref_conflict, "email says this credit is not an invoice payment") if link else (0.0, "")
    cand_custs = {ctx.ledger.invoices[i].customer_id for i in invs}
    if link and claim.customer_ids and not (cand_custs & claim.customer_ids):
        # the document tied to this credit says a different customer made the payment
        return w.claim_ref_conflict, "email ties this credit to another customer"
    refs = claim.refs
    if refs:
        if refs == invs:
            s += w.claim_ref_exact if claim.invoice_ids else w.claim_hint
            why.append("email names these invoices")
        elif refs < invs:
            s += w.claim_ref_partial
            why.append("email names some of these invoices")
        elif refs & invs:
            s += w.claim_ref_partial / 2
        elif link:
            # the email is about this very credit and names other invoices: its link is evidence against, not for
            s = w.claim_ref_conflict * (1.5 if claim.part == "part" else 1.0)
            why.append("email names other invoices")
    if claim.status == "promised" and cand.documented and refs == invs:
        why.append("promised transfers arrived as stated")
    elif claim.status == "promised":
        s = min(s, w.claim_promise) if s > 0 else s
        why.append("promise only")
    elif claim.status == "none":
        s = min(s, 0.0)
    if claim.part and len(cand.bank_ids) > 1:
        s += w.split_claim_marker
        why.append("email says part payment")
    return s, "; ".join(why)


def _date_options(lines) -> list[tuple]:
    """(first, last) payment dates to judge timing by: the actual dates, and for retries the bounced attempt's."""
    actual = (min(b.date for b in lines), max(b.date for b in lines))
    if not any(b.intended_date for b in lines):
        return [actual]
    intended = [b.intended_date or b.date for b in lines]
    return [actual, (min(intended), max(intended))]


def _date_score(dates, invs, referenced: bool, ctx: MatchContext) -> float:
    """0 when every invoice is inside its usual payment window, else the (negative) worst lateness penalty."""
    w, win = ctx.cfg.w, ctx.cfg.win
    first_day, pay_day = dates
    worst = 0.0
    for inv in invs:
        if first_day < inv.invoice_date - timedelta(days=win.advance_days):
            worst = min(worst, w.before_invoice)
            continue
        delta = (pay_day - inv.due_date).days
        if -win.before_due_days <= delta <= win.after_due_days:
            continue
        over = (delta - win.after_due_days) if delta > 0 else (-win.before_due_days - delta)
        pen = max(w.late_cap, w.late_base + w.late_per_week * over / 7)
        worst = min(worst, pen / 2 if referenced else pen)
    return worst


def score(cand: Candidate, ctx: MatchContext) -> float:
    w, L = ctx.cfg.w, ctx.ledger
    lines = [L.bank[b] for b in cand.bank_ids]
    invs = [L.invoices[i] for i in cand.invoice_ids]
    inv_set = set(cand.invoice_ids)
    custs = {i.customer_id for i in invs}
    ev = []
    logit = w.base

    # AL-13: a parent whose name maps to several subsidiaries pays a batch across them, and the email tied to
    # this very credit lists exactly these invoices
    group_payer = len(custs) > 1 and all(b.identity and custs <= set(b.identity) for b in lines) and any(
        c.status == "paid" and c.refs == inv_set for b in lines for c, _ in ctx.claim_links.get(b.txn_id, ()))

    # --- identity from bank text ---
    id_score, conflict, any_identity = None, False, False
    for b in lines:
        if not b.identity:
            continue
        any_identity = True
        if group_payer:
            cand.group_payer = True
            id_score = w.name_truncated
            ev.append("parent pays for these subsidiaries")
        elif custs <= set(b.identity) and len(custs) == 1:
            strength = b.identity[next(iter(custs))]
            s = w.name_ambiguous if b.identity_ambiguous else (w.name_full if strength == "full" else w.name_truncated)
            id_score = s if id_score is None else max(id_score, s)
        else:
            conflict = True
    if conflict:
        logit += w.name_conflict
        ev.append("payer name is another customer")
    elif id_score is not None:
        logit += id_score
        ev.append("payer name")

    # --- references in bank text ---
    refs = set()
    for b in lines:
        refs |= set(b.ref_invoices)
    ref_wrong_customer = refs and not ({L.invoices[i].customer_id for i in refs} & custs)
    if refs:
        if refs == inv_set:
            logit += w.ref_exact
            ev.append("bank text names exactly these invoices")
        elif refs <= inv_set:
            logit += w.ref_partial
            ev.append("bank text names some of these invoices")
        elif ref_wrong_customer and any_identity and not conflict:
            logit += w.ref_conflict / 2.5
            ev.append("bank text quotes another customer's invoice")
        else:
            logit += w.ref_conflict
            ev.append("bank text names other invoices")

    # --- customer documents ---
    linked = {}
    for b in lines:
        for claim, kind in ctx.claim_links.get(b.txn_id, ()):
            if kind == "utr" or claim not in linked:
                linked[claim] = kind
    related = dict(linked)
    for cid in custs:
        for claim in ctx.claims_by_customer.get(cid, ()):
            if claim in related or claim.status == "none" or not (claim.refs & inv_set):
                continue
            if claim.utr in ctx.returned_utrs and not any(
                    set(b.identity) & (ctx.returned_payers.get(claim.utr, set()) | claim.customer_ids) for b in lines):
                continue      # the email is about money that came back: only a retry by the same payer inherits it
            if ctx.claim_lines.get(id(claim)) and not (
                    claim.amount is not None and claim.currency == "INR" and
                    abs(claim.amount - sum(b.amount for b in lines)) <= claim.amount_tolerance + ctx.cfg.tol.bank_fee_max_paise):
                continue      # tied to another credit and its amount is not this one's: it describes that payment
            if claim.utr and len(claim.utr) >= 10 and claim.utr not in ctx.returned_utrs and all(
                    any(len(t) >= 10 for t in b.utr_tokens) and claim.utr not in b.utr_tokens for b in lines):
                continue      # the email names a different transfer (its UTR is not this credit's)
            day = claim.pay_date or claim.email_date
            if day and any(-ctx.cfg.win.claim_before_days - 3 <= (b.date - day).days <= ctx.cfg.win.claim_after_days + 5
                           for b in lines):
                related[claim] = None
    # an untied "we paid invoice X" from this payer, dated with this credit, whose invoices this credit could be
    # paying (short of them), says the money is for X: a set of *other* invoices is contradicted (DD-05, DD-10)
    others_named = False
    total = sum(b.amount for b in lines)
    for cid in custs:
        for claim in ctx.claims_by_customer.get(cid, ()):
            if claim in related or claim.status != "paid" or not claim.refs or claim.refs & inv_set \
                    or ctx.claim_lines.get(id(claim)) or claim.superseded:
                continue
            named = [ctx.ledger.invoices[i] for i in claim.refs]
            if any(i.currency != "INR" for i in named) or any(i.customer_id != cid for i in named):
                continue
            owed = sum(i.amount for i in named)
            day = claim.pay_date or claim.email_date
            if claim.amount is not None:
                # an email that states what was paid describes that amount: it speaks about this credit only if
                # the figures agree (otherwise it is about another transfer)
                fits = claim.currency == "INR" and \
                    abs(claim.amount - total) <= claim.amount_tolerance + ctx.cfg.tol.bank_fee_max_paise
            else:
                fits = owed * (1 - ctx.cfg.tol.max_explained_deduction_fraction) <= total <= owed
            if fits and claim.utr and len(claim.utr) >= 10 and not any(claim.utr in b.utr_tokens for b in lines):
                fits = False      # its UTR names another transfer
            if day and fits and all(abs((b.date - day).days) <= ctx.cfg.win.claim_after_days for b in lines):
                others_named = True
    best, worst, exact_sets = 0.0, 0.0, set()
    if others_named:
        worst = w.claim_ref_conflict
        cand.contradicted = True       # the payer said otherwise: a person decides (assigner caps p)
        ev.append("payer's email says this money is for other invoices")
    for claim, kind in related.items():
        s, why = _claim_score(cand, claim, kind, ctx)
        if kind and claim.status == "paid" and claim.part and claim.invoice_ids and not claim.superseded \
                and not (claim.invoice_ids & inv_set) \
                and {L.invoices[i].customer_id for i in claim.invoice_ids} <= custs:
            # the payer's own remittance for THIS credit says it pays other invoices of theirs (e.g. "part payment
            # against A"): a same-amount invoice B must not be auto-matched against the payer's word
            cand.contradicted = True
            ev.append("payer's remittance for this credit names other invoices")
        if s > best:
            best = s
        if s < worst:
            worst = s
        if claim.refs and kind:
            exact_sets.add(frozenset(claim.refs))
    if best or worst:
        logit += best + (worst if best <= 0 else worst / 2)
        ev.append(f"emails {best:+.1f}/{worst:+.1f}")
    nested = cand.documented and all(x <= inv_set for x in exact_sets) and set().union(*exact_sets) == inv_set
    if len(exact_sets) > 1 and not nested:
        # documents tied to this payment name different invoices: neither may carry a confident match
        logit += w.claim_contradiction - best / 2
        ev.append("emails disagree")
    claim_refs = set().union(*(c.refs for c in related if c.status != "none")) if related else set()

    if not any_identity and not refs and not linked and not claim_refs & inv_set:
        logit += w.unknown_payer
        ev.append("payer unknown")
    if any(b.named_stranger for b in lines) and not linked:
        if "named non-customer payer" not in ev:
            logit += w.named_stranger
            ev.append("named non-customer payer")

    # --- amount ---
    logit += {"exact": w.amount_exact, "fee": w.amount_fee, "fx": w.amount_fx, "gateway": w.amount_gateway,
              "declared": w.amount_declared}[cand.fit]
    ev.append(f"amount {cand.fit}")
    total = sum(b.amount for b in lines)
    if cand.fit == "exact" and (total % 100 != 0 or (total // 100) % 10 != 0):
        logit += w.specific_amount_exact
        ev.append("specific amount")
    if cand.fit == "gateway" and not any(b.gateway for b in lines):
        logit -= 3.0

    # --- dates ---
    # A possible retry of a bounced credit may be paying for the bounced attempt's invoice, or it may be the
    # next regular payment: judge its timing at whichever of the two dates fits better (ambiguity -> tie).
    referenced = (refs | claim_refs) >= inv_set
    options = _date_options(lines)
    if cand.documented:
        # a stated instalment schedule: the payer agreed the later dates; judge timing by when paying began
        options = [(d[0], d[0]) for d in options] + [(d[1], d[1]) for d in options]
    worst_date = max(_date_score(cand_dates, invs, referenced, ctx) for cand_dates in options)
    if worst_date == 0.0:
        logit += w.in_window
    else:
        logit += worst_date
        ev.append(f"date {worst_date:+.1f}")

    # --- shape ---
    covered = len(inv_set & (refs | claim_refs))
    extra = max(0, len(invs) - max(1, covered))
    if extra:
        logit += (w.extra_invoice_unsupported_exact if cand.fit == "exact" else w.extra_invoice_unsupported) * extra
        ev.append(f"{extra} unsupported extra invoices")
    if len(lines) > 1:
        logit += w.split_base
    if len(custs) > 1 and not group_payer:
        logit -= 4.0
        ev.append("invoices of several customers")

    cand.logit = logit
    cand.evidence = ev
    provenance = sorted({c.extractor for c in related})
    cand.features = {
        "identity": ("group_payer" if group_payer else "conflict" if conflict else
                     "none" if id_score is None else
                     "ambiguous" if id_score == w.name_ambiguous else
                     "full" if id_score == w.name_full else "truncated"),
        "bank_ref": ("none" if not refs else "exact" if refs == inv_set else
                     "partial" if refs <= inv_set else "conflict"),
        "claim_link": ("utr" if "utr" in linked.values() else "amount" if linked else "none"),
        "claim_ref": ("none" if not claim_refs else "exact" if claim_refs == inv_set else
                      "partial" if claim_refs & inv_set else "other"),
        "claim_best": round(best, 3), "claim_worst": round(worst, 3),
        "n_docs": len(related),
        "n_independent_sources": len({c.source.split("#")[0].split(":")[0] for c in related}),
        "contradicted": bool(others_named or len(exact_sets) > 1 and not nested),
        "fit": cand.fit,
        "specific_amount": cand.fit == "exact" and (total % 100 != 0 or (total // 100) % 10 != 0),
        "date_score": round(worst_date, 3),
        "n_lines": len(lines), "n_invoices": len(invs),
        "documented": cand.documented, "group_payer": group_payer,
        "unknown_payer": "payer unknown" in ev, "named_stranger": "named non-customer payer" in ev,
        "extra_invoices": extra,
        "provenance": "+".join(provenance) if provenance else "bank_only",
        "gateway": any(b.gateway for b in lines),
        "fx": any(i.currency != "INR" for i in invs),
        "retry": any(b.retry_of for b in lines),
    }
    return logit
