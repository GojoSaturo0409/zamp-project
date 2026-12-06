"""Bank statement understanding: parse descriptions, classify lines, pair reversals.

Description parsing is format-agnostic on purpose: instead of one regex per bank format it
extracts the three things every format carries in some form (digit references, runs of name
words, and invoice/PO references) so that unseen formats degrade gracefully.
"""

import re
from collections import defaultdict

from .config import (DESCRIPTION_STOPWORDS, GATEWAY_TOKENS, INDIVIDUAL_TRANSFER_PATTERN,
                     NON_CUSTOMER_PATTERNS, REVERSAL_PATTERNS, GATEWAY_CLAWBACK_PATTERN, Config)
from .identity import IdentityIndex
from .ledger import Ledger
from .model import (BANK_CUSTOMER, BANK_DEBIT, BANK_DUPLICATE, BANK_NON_CUSTOMER, BANK_REVERSAL,
                    BANK_REVERSED, BankLine)
from .text import alnum

REF_KEYWORDS = {"BILL", "BILLS", "INV", "INVOICE", "INVOICES", "REF", "NO", "INVNO", "BILLNO"}


def tokenize(desc: str) -> list[str]:
    return [t for t in re.split(r"[\s/\-\*_:|,;#()]+", desc.upper()) if t]


def parse_description(line: BankLine, ledger: Ledger, identity: IdentityIndex):
    toks = tokenize(line.description)
    line.digit_tokens = [t for t in toks if t.isdigit()]
    line.utr_tokens = [t for t in line.digit_tokens if len(t) >= 6]
    gw = [t for t in toks if any(t.startswith(g) for g in GATEWAY_TOKENS)]
    line.gateway = gw[0] if gw else None

    # runs of alphabetic name tokens
    runs, cur = [], []
    for t in toks:
        word = re.sub(r"[^A-Z&.]", "", t)
        is_name = word == t and len(t) >= 2 and t not in DESCRIPTION_STOPWORDS \
            and not any(t.startswith(g) for g in GATEWAY_TOKENS) and t not in ledger.invno_prefix_tokens
        if is_name:
            cur.append(t)
        elif cur:
            runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    line.name_runs = runs
    line.identity, line.identity_ambiguous = identity.match_bank_runs(runs)
    if not line.identity:
        line.identity, line.identity_ambiguous = identity.match_with_rail_words(toks)

    # invoice references
    refs = {}
    desc_norm = alnum(line.description)
    for i, t in enumerate(toks):
        if not t.isdigit() or not (3 <= len(t) <= 6):
            continue
        same_serial = ledger.by_serial.get(int(t), ())
        full = [inv for inv in same_serial if inv.invno_norm and inv.invno_norm in desc_norm]
        if full:
            for inv in full:
                refs[inv.invoice_id] = "invno"
            continue
        # walk back over a list of numbers to the keyword: "BILL 0510 0511 0512"
        j = i - 1
        while j >= 0 and toks[j].isdigit() and 3 <= len(toks[j]) <= 6:
            j -= 1
        if not (j >= 0 and (toks[j] in REF_KEYWORDS or toks[j] in ledger.invno_prefix_tokens)):
            continue
        hits = list(same_serial)
        if len(hits) > 1:
            # a bare serial shared by several invoices (e.g. different years): the payer decides, else nobody
            hits = [inv for inv in hits if inv.customer_id in line.identity] if line.identity else []
            if len(hits) != 1:
                continue
        for inv in hits:
            refs.setdefault(inv.invoice_id, "serial")
    # purchase-order references: alphanumeric POs anywhere, numeric POs as whole tokens or 8+ digit tails
    for po_norm, invs in _po_hits(desc_norm, line.digit_tokens, ledger):
        for inv in invs:
            refs.setdefault(inv.invoice_id, po_norm)
    line.ref_invoices = refs
    if not refs and ledger.invno_prefix_tokens:
        # TM-04: the payer quotes an invoice number in our own format that is not in this file (an older or
        # later period). The credit pays that invoice; an open invoice of the same amount is a coincidence.
        prefixes = "|".join(sorted(map(re.escape, ledger.invno_prefix_tokens), key=len, reverse=True))
        for m in re.finditer(rf"(?<![A-Z])(?:{prefixes})[\s\-/#:.]*(?:\d{{2,4}}[/\-])?(\d{{3,6}})\b", line.description):
            if int(m.group(1)) not in ledger.by_serial:
                line.suspect = True
                line.notes.append(f"quotes {m.group(0).strip()}, which is not in invoices.csv")
                break


def _po_hits(desc_norm: str, digit_tokens: list[str], ledger: Ledger):
    hits = []
    for tok in digit_tokens:
        if len(tok) >= 8:
            for inv in ledger.by_po.get(tok, ()):
                hits.append(("po", [inv]))
            for inv in ledger.by_po_digit_tail.get(tok[-8:], ()):
                if inv.po_norm.endswith(tok) and inv.po_norm != tok:
                    hits.append(("po_tail", [inv]))
    # alphanumeric POs (must contain a letter and a digit) found inside the squashed description
    for m in re.finditer(r"\d+", desc_norm):
        tail = desc_norm[: m.end()]
        for size in range(5, min(len(tail), 24) + 1):
            cand = tail[-size:]
            if cand in ledger.by_po and not cand.isdigit() and re.search(r"[A-Z]", cand):
                hits.append(("po", ledger.by_po[cand]))
    return hits


COMPANY_WORDS = {"LTD", "LIMITED", "PVT", "LLP", "HOLDINGS", "INDUSTRIES", "ENTERPRISES", "CORP", "CORPORATION", "INC",
                 "TRADERS", "TRADING", "GROUP", "FACTORS", "FINANCE", "FINSERV", "SOLUTIONS", "EXPORTS", "IMPORTS",
                 "INDUSTRIAL", "VENTURES", "LOGISTICS", "MILLS", "AGENCIES"}


def classify(ledger: Ledger, identity: IdentityIndex, cfg: Config):
    lines = sorted(ledger.bank.values(), key=lambda b: (b.date, b.txn_id))
    for b in lines:
        parse_description(b, ledger, identity)
        if b.amount < 0:
            b.kind = BANK_DEBIT
            continue
        desc = b.description
        if _non_customer_keyword(b, identity):
            b.kind = BANK_NON_CUSTOMER
            b.notes.append("non-customer keyword")
        elif re.search(INDIVIDUAL_TRANSFER_PATTERN, desc) and not b.identity:
            b.kind = BANK_NON_CUSTOMER
            b.notes.append("transfer from an individual")
        if b.kind == BANK_CUSTOMER and not b.identity and not b.gateway:
            words = set(re.findall(r"[A-Z]+", desc))
            b.named_stranger = bool(words & COMPANY_WORDS)
    _flag_unfamiliar_formats(lines)
    _flag_duplicates(lines)      # first: a re-imported copy must not look like a second candidate for a return
    _pair_reversals(lines, cfg)
    _flag_gateway_clawbacks(lines, cfg)
    _link_retries(lines, cfg)


RAIL_WORDS = {"NEFT", "RTGS", "IMPS", "UPI", "CLG", "CHQ", "CHEQUE", "ACH", "ECS", "NACH", "SWIFT", "TRF",
              "TRANSFER", "INWARD", "INWARDREMIT", "REMIT", "REMITTANCE", "BY", "FT", "INB", "MOB", "TT", "WIRE",
              "CASH", "DEP", "DEPOSIT", "CR", "CREDIT"}


def _first_token(desc: str) -> str:
    parts = re.split(r"[\s/*\-:#]+", desc.strip().upper())
    return parts[0] if parts else ""


def _flag_unfamiliar_formats(lines: list[BankLine]):
    """EV-04: an anonymous credit (no payer name, gateway or reference) in a description format seen nowhere else
    in this statement and using no payment-rail word. Nothing says who paid or why; it goes to a person."""
    seen = defaultdict(int)
    for b in lines:
        seen[_first_token(b.description)] += 1
    for b in lines:
        if b.amount <= 0 or b.kind != BANK_CUSTOMER or b.identity or b.gateway or b.ref_invoices:
            continue
        toks = set(re.split(r"[^A-Z0-9]+", b.description.upper()))
        if toks & RAIL_WORDS or seen[_first_token(b.description)] >= 3:
            continue
        b.suspect = True
        b.notes.append("unfamiliar anonymous description format")


def _flag_gateway_clawbacks(lines: list[BankLine], cfg: Config):
    """BK-10: a gateway chargeback/refund debit is recovered by netting it out of that gateway's next settlements,
    so those settlements no longer equal (invoice - fee). They may still be right; they may not be auto-matched."""
    for d in lines:
        if d.amount >= 0 or not d.gateway or not re.search(GATEWAY_CLAWBACK_PATTERN, d.description):
            continue
        gw = d.gateway[:4]
        for c in lines:
            if c.amount > 0 and c.kind == BANK_CUSTOMER and c.gateway and c.gateway[:4] == gw \
                    and 0 <= (c.date - d.date).days <= cfg.win.reversal_max_days:
                c.suspect = True
                c.notes.append(f"gateway clawback {d.txn_id} may be netted into this settlement")


def _non_customer_keyword(b: BankLine, identity: IdentityIndex) -> bool:
    """A non-customer keyword counts unless it is part of the identified payer's own name
    ('NEFT CR CAPITAL FOODS PVT LTD' is Capital Foods paying, not a capital receipt)."""
    hits = [m.group(0) for p in NON_CUSTOMER_PATTERNS for m in re.finditer(p, b.description)]
    if not hits:
        return False
    if not b.identity or b.identity_ambiguous:
        return True
    names = []
    for cid in b.identity:
        c = identity.customers.get(cid)
        if c:
            names += [alnum(n) for n in (c.legal_name, *c.aliases, *c.trading_names)]
    return not all(any(alnum(h) in n for n in names) for h in hits)


def _digit_overlap(a: BankLine, b: BankLine) -> bool:
    """Do two lines share a reference? Exact token, or one token is a 6+ digit tail of the other."""
    for x in a.utr_tokens:
        for y in b.utr_tokens:
            if x == y or (len(x) >= 6 and y.endswith(x)) or (len(y) >= 6 and x.endswith(y)) \
                    or (len(x) >= 6 and x in y) or (len(y) >= 6 and y in x):
                return True
    return False


def _pair_reversals(lines: list[BankLine], cfg: Config):
    credits_by_amount = defaultdict(list)
    for b in lines:
        if b.amount > 0 and b.kind == BANK_CUSTOMER:
            credits_by_amount[b.amount].append(b)
    for d in lines:
        if d.amount >= 0:
            continue
        looks_like_return = any(re.search(p, d.description) for p in REVERSAL_PATTERNS)
        cands = [c for c in credits_by_amount.get(-d.amount, ())
                 if c.kind == BANK_CUSTOMER and 0 <= (d.date - c.date).days <= cfg.win.reversal_max_days]
        if not cands and looks_like_return:
            # returned net of charges: a slightly smaller debit that carries the credit's reference
            near = [c for c in lines if c.amount > 0 and c.kind == BANK_CUSTOMER
                    and 0 <= (d.date - c.date).days <= cfg.win.reversal_max_days
                    and (-d.amount <= c.amount <= -d.amount * (1 + cfg.tol.reversal_charge_fraction) + 50_000
                         or c.amount <= -d.amount <= c.amount * (1 + cfg.tol.reversal_charge_fraction) + 50_000)
                    and _digit_overlap(c, d)]
            partial = [c for c in lines if c.amount > -d.amount and c.kind == BANK_CUSTOMER
                       and 0 <= (d.date - c.date).days <= cfg.win.reversal_max_days and _digit_overlap(c, d)]
            if not near and partial:
                # BK-08: part of a credit came back (partial return / chargeback). The credit no longer pays what
                # it looked like it paid; the remaining amount is unproven, so it goes to a person.
                for c in partial:
                    c.suspect = True
                    c.notes.append(f"partly returned by {d.txn_id}")
                d.kind = BANK_REVERSAL
                continue
            if not near:
                # no shared reference: a return-looking debit within the charge band of exactly one credit
                band = [c for c in lines if c.amount > 0 and c.kind == BANK_CUSTOMER
                        and 0 <= (d.date - c.date).days <= cfg.win.reversal_max_days
                        and abs(c.amount + d.amount) <= max(50_000, c.amount * cfg.tol.reversal_charge_fraction)]
                if len(band) == 1:
                    near = band
                else:
                    for c in band:
                        c.suspect = True
                        c.notes.append(f"possibly reversed by {d.txn_id}")
            if len(near) == 1:
                near[0].kind = BANK_REVERSED
                near[0].notes.append(f"reversed (net of charges) by {d.txn_id}")
                d.kind = BANK_REVERSAL
            for c in near if len(near) > 1 else ():
                c.suspect = True
            continue
        if not cands:
            continue
        by_ref = [c for c in cands if _digit_overlap(c, d)]
        if len(by_ref) == 1:
            chosen = by_ref
        elif len(cands) == 1 and looks_like_return:
            chosen = cands
        elif looks_like_return or by_ref:
            # several credits could have bounced: none of them may be auto-matched
            for c in (by_ref or cands):
                c.suspect = True
                c.notes.append(f"possibly reversed by {d.txn_id}")
            d.kind = BANK_REVERSAL
            continue
        else:
            continue   # an ordinary debit that happens to equal a credit
        c = chosen[0]
        c.kind = BANK_REVERSED
        c.notes.append(f"reversed by {d.txn_id}")
        d.kind = BANK_REVERSAL
        d.notes.append(f"reverses {c.txn_id}")


def _link_retries(lines: list[BankLine], cfg: Config):
    """After a bounce, the payer usually re-sends the same amount. The retry pays what the bounced attempt
    was paying, so its timing is judged at the bounced attempt's date."""
    # Pair one-to-one by the smallest gap: a retry re-sends the most recent bounce. Pairing in file order let an
    # older bounce (whose own retry never came) take a later bounce's retry, timing it at the wrong date.
    pairs = []
    for r in lines:
        if r.kind != BANK_REVERSED or not r.identity or r.identity_ambiguous:
            continue
        for n in lines:
            if n.kind == BANK_CUSTOMER and n.amount == r.amount \
                    and 0 < (n.date - r.date).days <= cfg.win.reversal_max_days and set(n.identity) == set(r.identity):
                pairs.append(((n.date - r.date).days, r.date, r.txn_id, n.txn_id, r, n))
    used_r, used_n = set(), set()
    for _, _, rid, nid, r, n in sorted(pairs, key=lambda t: t[:4]):
        if rid in used_r or nid in used_n:
            continue
        n.retry_of, n.intended_date = r.txn_id, r.date
        n.notes.append(f"retry of {r.txn_id}")
        used_r.add(rid)
        used_n.add(nid)


def _flag_duplicates(lines: list[BankLine]):
    seen, by_ref = {}, {}
    for b in lines:
        if b.amount <= 0 or b.kind != BANK_CUSTOMER:
            continue
        refs = frozenset(t for t in b.utr_tokens if len(t) >= 10)
        if refs:
            rk = (b.date, b.amount, refs)
            if rk in by_ref:
                # same rail reference, day and amount: one transfer exported twice, whatever the narrative says
                b.kind = BANK_DUPLICATE
                b.notes.append(f"duplicate of {by_ref[rk].txn_id} (same reference)")
                continue
            by_ref[rk] = b
        k = (b.date, b.amount, b.description)
        if k in seen and b.utr_tokens and seen[k].utr_tokens == b.utr_tokens:
            b.kind = BANK_DUPLICATE
            b.notes.append(f"duplicate of {seen[k].txn_id}")
        elif k in seen:
            # same day, amount and text but no distinguishing reference: keep both, trust neither
            b.suspect = seen[k].suspect = True
        else:
            seen[k] = b
