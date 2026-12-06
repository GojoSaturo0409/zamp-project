"""Investigation of credits the engine did not confidently reconcile (deterministic, LLM-free, read-only).

    investigate(ctx, txn_id) -> {"status", "candidates", "evidence", "missing", "explanation"}
    investigate_all(ctx)     -> {txn_id: report} for every customer credit not in a match

Statuses:
  confirmed_match        the engine itself already matched this credit (the investigator never upgrades anything)
  review_recommendation  exactly one candidate group fits AND it has identity or document support
  unresolved             anything else; `missing` says which evidence would settle it

It only reads the finished pipeline Context: ledger, identity results on the bank line, claims, candidate groups
and reversal/retry links. It never invents ids (every id it reports exists in the ledger), never calls the LLM and
never changes ctx.result: posting stays with the decision policy and validation.
"""

from __future__ import annotations

from .model import BANK_CUSTOMER, BANK_REVERSED

CLAIM_WINDOW_DAYS = 15


def _matched_groups(ctx):
    return [g for g in ctx.result.get("matches", [])], [g for g in ctx.result.get("needs_review", [])]


def _inr(paise):
    return f"INR {paise / 100:,.2f}"


def _related_claims(ctx, b):
    """Documents that could be about this credit: tied by UTR/amount, or from its payer within the date window."""
    mc = ctx.match
    out = {}
    if mc is not None:
        for claim, kind in mc.claim_links.get(b.txn_id, ()):
            out[id(claim)] = (claim, f"linked by {kind}")
    for claim in (mc.claims if mc is not None else ctx.claims):
        if id(claim) in out:
            continue
        why = None
        if claim.utr and claim.utr in b.utr_tokens:
            why = "quotes this credit's UTR"
        elif set(b.identity) & claim.customer_ids:
            day = claim.pay_date or claim.email_date
            if day is None or abs((b.date - day).days) <= CLAIM_WINDOW_DAYS:
                why = "from the identified payer, dated near this credit"
        elif claim.amount is not None and claim.currency == "INR" and \
                abs(claim.amount - b.amount) <= max(claim.amount_tolerance, ctx.cfg.tol.bank_fee_max_paise):
            why = "states this amount"
        if why:
            out[id(claim)] = (claim, why)
    return list(out.values())


def investigate(ctx, txn_id: str) -> dict:
    L = ctx.ledger
    b = L.bank.get(txn_id)
    if b is None:
        return {"status": "unresolved", "candidates": [], "evidence": [], "missing": ["bank line not found"],
                "explanation": f"{txn_id} is not in the bank file."}
    matches, reviews = _matched_groups(ctx)
    for g in matches:
        if txn_id in g["bank_ids"]:
            return {"status": "confirmed_match", "candidates": [g], "evidence": ["matched by the engine"],
                    "missing": [], "explanation": f"{txn_id} was matched by the engine to {', '.join(g['invoice_ids'])}."}

    evidence, missing = [], []
    if b.kind == BANK_REVERSED or b.suspect:
        rev = [x.txn_id for x in L.bank.values() if x.amount < 0 and
               set(t for t in x.utr_tokens if len(t) >= 6) & set(b.utr_tokens)]
        why = "credit was returned/reversed" if b.kind == BANK_REVERSED else "credit is suspect (possible reversal or duplicate)"
        evidence.append(why + (f" by {', '.join(rev)}" if rev else ""))
        if b.kind == BANK_REVERSED:
            return {"status": "unresolved", "candidates": [], "evidence": evidence,
                    "missing": ["a settling credit: this money came back"],
                    "explanation": f"{txn_id} ({_inr(b.amount)}) bounced; a bounced payment settles nothing."}
    if b.kind != BANK_CUSTOMER or b.amount <= 0:
        return {"status": "unresolved", "candidates": [], "evidence": [f"bank line kind: {b.kind}"],
                "missing": [], "explanation": f"{txn_id} is not a customer credit."}
    if b.retry_of:
        evidence.append(f"possible retry of bounced credit {b.retry_of}")

    # identity / aliases
    if b.identity:
        names = ", ".join(f"{c} ({L.customers[c].legal_name}, {s})" for c, s in sorted(b.identity.items())
                          if c in L.customers)
        evidence.append(f"payer resolved to {names}" + (" - ambiguous" if b.identity_ambiguous else ""))
    else:
        missing.append("payer identity (no customer name, alias or trading name in the bank text)")
    if b.named_stranger:
        evidence.append("bank text names a company that is not a customer")
    # references in the description
    if b.ref_invoices:
        evidence.append("bank text references " + ", ".join(
            f"{L.invoices[i].invoice_no} ({how})" for i, how in sorted(b.ref_invoices.items()) if i in L.invoices))
    else:
        missing.append("invoice reference in the bank text")
    # documents
    docs = _related_claims(ctx, b)
    for claim, why in docs:
        refs = sorted(getattr(claim, "refs", set()) or claim.invoice_ids)
        evidence.append(f"{claim.source} [{claim.extractor}, {claim.status}] {why}" +
                        (f"; names {', '.join(L.invoices[i].invoice_no for i in refs if i in L.invoices)}" if refs else ""))
    if not docs:
        missing.append("remittance email or payment advice for this credit")
    if not any(c.extractor == "llm_image" for c, _ in docs):
        missing.append("scanned payment advice")

    # candidate groups the engine generated for this credit, ranked by its own probability
    used_inv = {i for g in matches for i in g["invoice_ids"]}
    cands = [c for c in ctx.candidates if b.txn_id in c.bank_ids and not (set(c.invoice_ids) & used_inv)]
    cands.sort(key=lambda c: (-c.p, -c.logit, c.invoice_ids))
    cand_out = [{"bank_ids": list(c.bank_ids), "invoice_ids": list(c.invoice_ids), "customer_id": c.customer_id,
                 "fit": c.fit, "p": round(c.p, 4), "evidence": list(c.evidence)} for c in cands[:10]]
    # open same-customer and same-amount invoices (retrieval, for the explanation)
    lo, hi = b.amount - ctx.cfg.tol.bank_fee_max_paise, b.amount + ctx.cfg.tol.bank_fee_max_paise
    same_amount = [i for i in L.inr_invoices_between(b.amount, hi) if i.invoice_id not in used_inv]
    if same_amount:
        custs = {i.customer_id for i in same_amount}
        evidence.append(f"{len(same_amount)} open invoice(s) of {len(custs)} customer(s) within the bank-fee tolerance")
        if len(custs) > 1 and not b.identity:
            missing.append("something that separates the customers with equal-amount invoices")

    reviewed = next((g for g in reviews if txn_id in g["bank_ids"]), None)
    supported = [c for c in cands if c.features.get("identity") in ("full", "truncated", "group_payer")
                 or c.features.get("claim_ref") in ("exact", "partial") or c.features.get("bank_ref") == "exact"
                 or c.features.get("claim_link") == "utr"]
    distinct = {c.key for c in cands}
    if len(distinct) == 1 and supported and not supported[0].contradicted:
        c = supported[0]
        return {"status": "review_recommendation", "candidates": cand_out, "evidence": evidence, "missing": missing,
                "explanation": f"{txn_id} ({_inr(b.amount)}) has exactly one fitting group "
                               f"{list(c.invoice_ids)} (p={c.p:.2f}) with identity or document support; "
                               f"a person should confirm it" + (" (already in needs_review)." if reviewed else ".")}
    if not cands:
        missing.append("any open invoice whose amount fits this credit")
        why = "no candidate group fits"
    elif len(distinct) > 1:
        missing.append("evidence that separates the competing groups")
        why = f"{len(distinct)} competing groups fit"
    else:
        why = "the only fitting group has no identity or document support" if not supported else \
            "the payer's documents contradict the only fitting group"
    return {"status": "unresolved", "candidates": cand_out, "evidence": evidence, "missing": missing,
            "explanation": f"{txn_id} ({_inr(b.amount)}): {why}; nothing is posted."}


def investigate_all(ctx) -> dict:
    matched = {b for g in ctx.result.get("matches", []) for b in g["bank_ids"]}
    return {t: investigate(ctx, t) for t, b in sorted(ctx.ledger.bank.items())
            if b.amount > 0 and t not in matched and b.kind in (BANK_CUSTOMER, BANK_REVERSED)}
