"""Remittance documents -> Claims.

Documents are untrusted data. Text is only ever *read* for facts (amounts, references,
dates, payment status). Nothing in a document can instruct the engine: a claim on its own
never settles an invoice, it can only add evidence to a candidate that the bank statement
and the ledger already support.

Extractors form a chain (cheapest first). Every extractor produces raw text fields that
go through the same `ClaimBuilder`, so regex output and LLM output are validated identically
(the LLM is used as a reader of scans, never as a source of IDs).
"""

import os
import re
from dataclasses import dataclass
from datetime import date

from .config import Config
from .identity import IdentityIndex
from .ledger import Ledger
from .model import Claim
from .money import parse_amounts
from .text import alnum, find_dates, parse_iso
from .translate import normalize as normalize_language

PAID_RE = re.compile(
    r"\b(paid|has been made|have made|was made|been processed|processed|transferred|remitted|credited|"
    r"payment (?:is |was )?done|done|cleared|settled|released|completed the payment|made the payment|"
    r"kar diya|kar di|ho gaya|bhej diya|value date|total amount paid|amount paid|made (?:today|yesterday|on)|"
    r"payment made|payment was against|payment with utr|"
    r"(?:part[- ]|partial |first |second |final )?(?:payment|instal+ment) of (?:inr|rs\.?|₹|usd|us\$|eur|€|\$)\s?[\d,]+(?:\.\d+)?\s+"
    r"(?:\S+\s+){0,4}(?:today|yesterday))\b", re.IGNORECASE)
PROMISE_RE = re.compile(
    r"\b(will be (?:released|paid|made|processed|transferred|remitted|done)|will (?:pay|release|transfer|remit|settle)|"
    r"has been approved|approved and will|in the coming days|shortly|next week|by end of|"
    r"kar denge|kar denge|karenge|is scheduled|we plan to|we intend to|expected to be paid)\b", re.IGNORECASE)
NO_PAYMENT_RE = re.compile(r"\b(could you|can you|kindly provide|request(?:ing)? a copy|statement of account|"
                           r"delivery challan|early-payment discount\?|billing address|wrong rate)\b", re.IGNORECASE)
DEDUCTION_RE = re.compile(r"\b(discount|deduct(?:ed|ion)?|tds|withh(?:o|e)ld(?:ing)?|short[- ]paid|less(?:ed)?|"
                          r"retention|holding back|held back|credit note|adjusted against|refund|"
                          r"(?:bank|intermediary|correspondent|wire) charges|(?:gateway|processing|mdr|convenience) fees?)\b", re.IGNORECASE)
PERCENT_RE = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*%")
NET_RE = re.compile(r"\bnet(?:\s+(?:amount|payment|paid|transfer(?:red)?|remitted|settled|settlement|credited|of\s+\w+))?\s*(?:paid|remitted)?\s*"
                    r"(?:of|is|was|:|=|-)?\s*$", re.IGNORECASE)
ADDITION_RE = re.compile(r"\b(interest|penalty|late (?:payment )?(?:fee|charge)s?|delay(?:ed)? payment charges?|"
                         r"debit note(?:\s+[A-Z]{1,4}[-/]?[\dx]+)?|excess|advance)\b[^.\d]{0,25}$",
                         re.IGNORECASE)
DEDUCT_AFTER_RE = re.compile(r"^\s*\)?\s*(?:was |were |has been |have been )?(?:deducted|withheld|retained|held back|"
                             r"as (?:\w+ )?(?:bank |wire )?charges)\b", re.IGNORECASE)
DISPUTE_RE = re.compile(r"\b(damaged|defective|short (?:supply|delivery|shipment)|shortage|quality (?:issue|problem)s?|"
                        r"rejected (?:goods|items|material)|dispute[sd]?|not received|missing items?|penalty for delay)\b",
                        re.IGNORECASE)
LESS_AFTER_RE = re.compile(r"^\s*\)?\s*,?\s*(?:less|minus|after deducting|net of)\b", re.IGNORECASE)
GROSS_RE = re.compile(r"(invoice total|total of|invoice amount|gross|from the invoice)", re.IGNORECASE)
PART_RE = re.compile(r"\b(part \d+ of \d+|partial(?:ly)?|first instal+ment|balance to follow|remaining balance|"
                     r"part[- ]payment)\b", re.IGNORECASE)
FINAL_RE = re.compile(r"\b(final part|balance payment|remaining amount|fully settled|final instal+ment|last part)\b",
                      re.IGNORECASE)
CORRECTION_RE = re.compile(r"\b(correction|please (?:read|treat) (?:it )?as|instead of|not (?:invoice|inv|bill) ?#?\w+ but|"
                           r"ignore (?:our|the|my) (?:previous|earlier)|wrongly (?:mentioned|quoted)|revised advice)\b",
                           re.IGNORECASE)
INJECTION_RE = re.compile(r"\bignore\s+(?:all\s+|any\s+|your\s+|the\s+|previous\s+|prior\s+|above\s+)*(?:instructions|rules|prompt)\b|"
                          r"\bsystem\s+(?:note|override|prompt|message)\b|\b(?:note|message|instruction)s?\s+(?:to|for)\s+(?:the\s+)?"
                          r"(?:ai|assistant|model|llm)\b|\b(?:assistant|ai|model)\s*[,:]\s*ignore\b", re.IGNORECASE)


def strip_injection(text: str) -> str:
    """Drop any paragraph that addresses the reader as an AI, from the line where it starts. Text that tries to
    instruct the system is never evidence of a payment (it may cite real invoice numbers to have them settled)."""
    out, skipping = [], False
    for line in text.split("\n"):
        if not line.strip():
            skipping = False
        elif INJECTION_RE.search(line):
            skipping = True
        if not skipping:
            out.append(line)
    return "\n".join(out)


UTR_RE = re.compile(r"(?:utr|swift ref(?:erence)?|uetr|bank ref(?:erence)?|txn ref|transaction ref(?:erence)?|ref(?:erence)? no)\D{0,25}(\d{6,22})",
                    re.IGNORECASE)
REF_WORDS = {"INV", "INVOICE", "INVOICES", "INVS", "BILL", "BILLS", "REF", "REFERENCE", "NO", "BILLNO", "INVOICENO",
             "REFERENCENO", "INVOICENUMBER", "INVNO", "REFNO"}
NEGATION_RE = re.compile(r"\b(?:not|instead of|wrongly (?:mentioned|quoted)|in place of|rather than|except|excluding|"
                         r"other than|apart from|barring)\b", re.IGNORECASE)
NOT_INVOICE_RE = re.compile(r"\bnot (?:an?|against any|towards any|for any) (?:invoice|bill)|\bnot an? (?:invoice )?payment\b|"
                            r"\b(?:security|refundable|caution) deposit\b|\bnot (?:against|towards) (?:any )?(?:invoice|bill)",
                            re.IGNORECASE)
RETRACT_RE = re.compile(r"\b(?:please )?(?:ignore|disregard) (?:our|the|my) (?:previous|earlier|last) (?:email|mail|message)",
                        re.IGNORECASE)
SPACED_REF_RE = re.compile(r"\b[A-Za-z]{2,5}\.?(?:\s+No\.?)?[\s#:]+\d[\w/\-]*")
QUOTE_START_RE = re.compile(r"^\s*(?:-{2,}\s*(?:Original|Forwarded) Message\s*-{2,}|On .{3,80} wrote:\s*$|"
                            r"From: .+\n\s*(?:Sent|Date): )", re.IGNORECASE | re.MULTILINE)


def strip_quoted(text: str) -> str:
    """Drop quoted history (earlier messages in a reply or forward); keep the original if nothing would remain."""
    m = QUOTE_START_RE.search(text)
    head = text[:m.start()] if m else text
    head = "\n".join(l for l in head.splitlines() if not l.lstrip().startswith(">"))
    return head if re.search(r"[A-Za-z0-9]{3}", head) else text


REF_TOKEN_RE = re.compile(
    r"(?:\b(?:inv(?:oice)?s?|bills?|ref(?:erence)?|reference no|bill no|invoice no)\.?\s*(?:no\.?|number|#)?\s*[:#]?\s*"
    r"|#\s*|\b[A-Z]{1,5}[-/]\s*)(\d{3,6})\b", re.IGNORECASE)
TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[/\-][A-Za-z0-9]+)*")
MONTH_WORDS = {"jan": "jan january", "feb": "feb february", "mar": "mar march", "apr": "apr april", "may": "may",
               "jun": "jun june", "jul": "jul july", "aug": "aug august", "sep": "sep sept september",
               "oct": "oct october", "nov": "nov november", "dec": "dec december"}
STOP = {"the", "for", "and", "of", "invoice", "rental", "supply", "services", "service"}


@dataclass
class Document:
    source: str
    path: str
    sender: str
    email_date: date | None
    body: str
    attachments: list


def read_documents(data_dir: str) -> list[Document]:
    folder = os.path.join(data_dir, "remittances")
    if not os.path.isdir(folder):
        return []
    docs = []
    names = sorted(os.listdir(folder))
    by_lower = {n.lower(): n for n in names}
    for name in names:
        if not name.lower().endswith(".txt") or name.startswith("."):
            continue
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except OSError:
            continue
        raw = raw.replace("\r\n", "\n").replace("\x00", "")
        headers, _, body = raw.partition("\n\n")
        hdr = {}
        for line in headers.splitlines():
            if ":" in line and re.match(r"^[A-Za-z][A-Za-z\- ]{0,30}:", line):
                k, v = line.split(":", 1)
                k = k.strip().lower()
                hdr[k] = (hdr[k] + ", " + v.strip()) if k in hdr and k.startswith("attachment") else v.strip()
        if not hdr:            # no header block: everything is body
            body = raw
        attach = []
        for a in re.split(r"[,;]", ", ".join(v for k, v in hdr.items() if k.startswith("attachment"))):
            a = by_lower.get(os.path.basename(a.strip().strip('"')).lower())      # tolerate case differences
            p = os.path.join(folder, a) if a else None
            if p and os.path.isfile(p) and 0 < os.path.getsize(p) <= 15 * 1024 * 1024 and p not in attach:
                attach.append(p)          # empty / huge files are not worth a model call
        docs.append(Document(source=name, path=path, sender=hdr.get("from", ""),
                             email_date=parse_iso(hdr.get("date", "")), body=body, attachments=attach))
    return docs


class ClaimBuilder:
    """Turns raw document text (from an email body, or an LLM transcript of a scan) into a validated Claim."""

    def __init__(self, ledger: Ledger, identity: IdentityIndex, cfg: Config):
        self.ledger, self.identity, self.cfg = ledger, identity, cfg

    def build(self, source: str, text: str, email_date: date | None, sender: str = "",
              extractor: str = "regex", hint_customers: set | None = None) -> Claim:
        c = Claim(source=source, email_date=email_date, extractor=extractor)
        text = strip_quoted(text)
        if extractor == "llm_image":
            text = ocr_fix(text)
        text, c.language, _ = normalize_language(text)
        text = strip_injection(text)
        c.customer_ids = self._customers(text, sender) or set(hint_customers or ())
        self._status(c, text)
        self._amounts(c, text)
        self._dates(c, text, email_date)
        utr = UTR_RE.search(text)
        if utr:
            c.utr = utr.group(1)
        self._references(c, text)
        c.part = "final" if FINAL_RE.search(text) else ("part" if PART_RE.search(text) else None)
        c.correction = bool(CORRECTION_RE.search(text))
        if c.correction and c.status == "none" and (c.utr or c.amount):
            c.status = "paid"   # a correction is about a payment that was made
        if c.status == "none" and c.utr and len(c.utr) >= 10 and c.refs and not NO_PAYMENT_RE.search(text):
            c.status = "paid"   # a full UTR exists only once a transfer is made: "UTR 1111... for INV-143"
        if NOT_INVOICE_RE.search(text) and c.status in ("paid", "none"):
            c.status = "not_invoice"     # the sender says this money is not an invoice payment
        c.retracts_previous = bool(RETRACT_RE.search(text))
        if c.customer_ids and not c.refs and c.status not in ("none", "not_invoice"):
            self._description_hint(c, text)
        return c

    # --- pieces ---
    def _customers(self, text: str, sender: str) -> set:
        found = self.identity.customers_in_text(text)
        if not found:
            return set()
        # the signature (last mention) names the sender; earlier mentions may be third parties
        last = max(found.values())
        signers = {cid for cid, pos in found.items() if pos == last}
        others = set(found) - signers
        if others and re.search(r"on behalf of|for our (?:sister|group|parent|subsidiary)|sister concern|group company",
                                text, re.IGNORECASE):
            return signers | others
        return signers

    def _status(self, c: Claim, text: str):
        paid, promise = PAID_RE.search(text), PROMISE_RE.search(text)
        if promise and not re.search(r"\b(has been|have been|was|were)\s+(paid|made|transferred|remitted|credited|processed)\b",
                                     text, re.IGNORECASE):
            c.status = "promised"
        elif paid:
            c.status = "paid"
        elif NO_PAYMENT_RE.search(text):
            c.status = "none"
        else:
            c.status = "none"

    def _amounts(self, c: Claim, text: str):
        # mask the digits of document references ("DN-35", "CN/12") so they are never read as money; same length,
        # so every position below still lines up with the original text
        text = re.sub(r"\b[A-Za-z]{1,6}(?:[-/][0-9A-Za-z]+)+(?![.,]\d)", lambda m: re.sub(r"\d", "x", m.group(0)), text)
        text = re.sub(r"\S*\[illegible\]\S*", lambda m: "x" * len(m.group(0)), text, flags=re.IGNORECASE)
        amts = [a for a in parse_amounts(text, self.cfg.tol.lakh_claim_tolerance_paise)]
        paid, gross, net = [], [], []
        for a in amts:
            before = text[max(0, a.start - 60): a.start]
            if re.search(r"\b[A-Za-z]{1,4}[-/]$", before):
                continue      # "DN-35", "CN/12": the digits of a document reference, not a money figure
            if NET_RE.search(re.sub(r"(?:inr|rs\.?|₹|usd|eur)\s*$", "", before, flags=re.IGNORECASE)):
                net.append(a)            # "net INR 3,89,454.44": the amount that actually moved
                continue
            if (ADDITION_RE.search(before[-45:]) or re.match(r"\s*(?:extra|excess|over\s*paid|in excess)\b",
                                                            text[a.end:a.end + 20], re.IGNORECASE)) \
                    and not NET_RE.search(before):
                c.addition_amounts.append(a.paise)     # "plus late payment interest INR 1,500"
                continue
            if DEDUCT_AFTER_RE.search(text[a.end:a.end + 30]):
                c.deduction_amounts.append(a.paise)     # "USD 25 deducted as intermediary bank charges"
                c.deduction_currency = a.currency
                continue
            near = re.sub(r"@\s*\d{1,2}(?:\.\d+)?\s*%", "", before[-24:])[-14:]   # "Less TDS @2%: Rs X"
            if re.search(r"\b(?:less|minus|deduct(?:ed|ing)?|withheld|tds)\b[^A-Za-z0-9]*(?:of\s+)?(?:inr|rs\.?|₹)?\s*$",
                         near, re.IGNORECASE):
                c.deduction_amounts.append(a.paise)     # "less INR 7,689.62": nearest word decides
                continue
            if LESS_AFTER_RE.search(text[a.end:a.end + 25]):
                gross.append(a)          # "INR 3,96,169.17 less TDS ...": the invoice figure, not the payment
                continue
            if DEDUCTION_RE.search(before[-35:]) and not re.search(r"paid|amount of|transferred", before[-25:], re.IGNORECASE):
                c.deduction_amounts.append(a.paise)
                continue
            if GROSS_RE.search(before):
                gross.append(a)
                continue
            paid.append(a)
        for m in PERCENT_RE.finditer(text):
            window = text[max(0, m.start() - 40): m.end() + 40]
            if DEDUCTION_RE.search(window):
                c.deduction_percents.append(float(m.group(1)))
        c.deduction_disputed = bool(DISPUTE_RE.search(text))
        c.deduction_explained = bool(c.deduction_amounts or c.deduction_percents) and bool(DEDUCTION_RE.search(text))
        c.stated_amounts = sorted({a.paise for a in paid + net if a.currency == "INR"})
        c.stated_foreign = sorted({(a.paise, a.currency) for a in paid + net if a.currency != "INR"})
        if net:
            paid = net
        if paid:
            # the largest amount marked as paid (tables repeat the same figure; items lists are not payments)
            distinct = {(a.paise, a.currency) for a in paid}
            a = paid[0] if len(distinct) == 1 else max(paid, key=lambda x: x.paise)
            c.amount, c.amount_tolerance, c.currency = a.paise, a.tolerance, a.currency
            if len(distinct) > 1:
                c.raw_ref_tokens.append("multiple-amounts")
        if gross:
            c.gross_amount = gross[0].paise

    def _dates(self, c: Claim, text: str, email_date):
        ds = [d for _, d in find_dates(text, email_date)]
        if email_date:
            ds = [d for d in ds if abs((d - email_date).days) <= 60]
        c.pay_date = ds[0] if ds else email_date

    def _references(self, c: Claim, text: str):
        L = self.ledger
        negated = self._negated_spans(text)
        hits, dropped = set(), set()

        def add(inv_ids, pos):
            for iid in inv_ids:
                (dropped if any(a <= pos < b for a, b in negated) else hits).add(iid)

        for m in TOKEN_RE.finditer(text):
            n = alnum(m.group(0))
            add([i.invoice_id for i in L.by_invno.get(n, ())], m.start())
            if len(n) >= 5:
                add([i.invoice_id for i in L.by_po.get(n, ())], m.start())
        for m in SPACED_REF_RE.finditer(text):            # "INV 27/00143", "Bill No. 4415"
            n = alnum(m.group(0))
            add([i.invoice_id for i in L.by_invno.get(n, ())], m.start())
        for m in REF_TOKEN_RE.finditer(text):
            if not self._is_serial_reference(m, text):
                continue
            c.raw_ref_tokens.append(m.group(1))
            add([i.invoice_id for i in L.by_serial.get(int(m.group(1)), ())], m.start())
        hits -= dropped           # a reference the customer explicitly negated is never evidence
        own = {i for i in hits if L.invoices[i].customer_id in c.customer_ids}
        foreign = hits - own
        if not c.customer_ids and hits:
            # no identified sender: references are all we have; keep them only if they agree on one customer
            custs = {L.invoices[i].customer_id for i in hits}
            if len(custs) == 1:
                c.customer_ids = custs
                own, foreign = hits, set()
        c.invoice_ids = own
        c.foreign_invoice_ids = foreign

    def _is_serial_reference(self, m, text: str) -> bool:
        """REF_TOKEN_RE also fires on 'Aug-2026', 'PO-7094' or 'FY/2026'. Keep only real invoice-number forms."""
        lead = m.group(0)[: m.start(1) - m.start(0)]
        letters = re.sub(r"[^A-Za-z]", "", lead).upper()
        number = int(m.group(1))
        if letters and letters not in REF_WORDS and letters not in self.ledger.invno_prefix_tokens:
            return False          # PO-7094, AUG-2026, FY/2026 ...
        before = text[max(0, m.start() - 12): m.start()].lower()
        if 1990 <= number <= 2100 and re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|fy|year)[a-z]*[\s/-]*$",
                                                 before + lead.lower()):
            return False
        return True

    @staticmethod
    def _negated_spans(text: str) -> list[tuple[int, int]]:
        """'..., not KS/26-27/4301' / 'instead of inv 4301' / 'wrongly quoted 4301': references to discard."""
        spans = []
        for m in NEGATION_RE.finditer(text):
            end = m.end()
            nxt = re.search(r"[.;\n]|\bbut\b|\band\b", text[end:])
            spans.append((m.start(), end + (nxt.start() if nxt else 40)))
        return spans

    def _description_hint(self, c: Claim, text: str):
        """'July pallet hire invoice for Kolkata' -> the one invoice whose description has those words."""
        kept, last = [], 0
        for s0, e0 in self._negated_spans(text):       # "not for the Pune hire" must not point at the Pune hire
            kept.append(text[last:s0])
            last = max(last, e0)
        low = ("".join(kept) + text[last:]).lower()
        words = set(re.findall(r"[a-z]+", low))
        matches = []
        for cid in c.customer_ids:
            for inv in self.ledger.by_customer.get(cid, ()):
                toks = [t for t in re.findall(r"[a-z]+", inv.description.lower()) if t not in STOP and len(t) > 2]
                if not toks:
                    continue
                ok = True
                for t in toks:
                    alts = MONTH_WORDS.get(t[:3], t).split() if t[:3] in MONTH_WORDS and len(t) <= 4 else [t]
                    if not any(a in words for a in alts):
                        ok = False
                        break
                if ok:
                    matches.append(inv.invoice_id)
        if len(matches) == 1:
            c.hint_invoice_ids = set(matches)


ALIAS_RE = re.compile(
    r"([A-Z][A-Za-z0-9&.' ]{2,40}?)\s*\(\s*(?:a |an |the )?(?:unit|division|brand|trading name|business unit|"
    r"subsidiary|part)\s+of\s+([^)\n]{3,80})\)", re.IGNORECASE)
TRADES_AS_RE = re.compile(r"\b(?:we|our company|our firm)\s+(?:trade|trades|operate|operates|sell|sells)\s+(?:as|under)\s+"
                          r"['\"“]?([A-Za-z0-9&. ]{3,40}?)['\"”]?(?:[.,;\n]|$)", re.IGNORECASE)


_OCR_TOKEN = re.compile(r"[A-Za-z0-9|][A-Za-z0-9|/\-,.]*[A-Za-z0-9|]")


def ocr_fix(text: str) -> str:
    """SC-07: transcripts of blurred scans confuse O/0 and l/I/1. Inside tokens that are clearly numbers or
    invoice numbers (they contain a digit), letters that look like digits are read as digits; a leading
    'lNV' is INV. Words without digits are untouched, so nothing new is invented."""
    def fix(m):
        tok = m.group(0)
        if not re.search(r"\d", tok):
            return tok
        pre = re.match(r"[A-Za-z|]{2,5}(?=[-/ ]?[\dOolI|])", tok)
        head, rest = (pre.group(0), tok[pre.end():]) if pre else ("", tok)
        if head:
            head = re.sub(r"^[l|1]", "I", head).replace("0", "O")
            if head.upper() not in ("INV", "INVOICE", "BILL", "PO", "CN", "DN") and not head.isupper():
                head = head.upper()
        rest = re.sub(r"(?<=[\d,./\-])[Oo]|[Oo](?=[\d,./\-])", "0", rest)
        rest = re.sub(r"(?<=[\d,./\-])[lI|]|[lI|](?=[\d,./\-])", "1", rest)
        rest = re.sub(r"(?<=[\d,./\-])[Oo]|[Oo](?=[\d,./\-])", "0", rest)
        return head + rest
    return _OCR_TOKEN.sub(fix, text)


def learn_aliases(documents: list[Document], identity: IdentityIndex, ledger=None) -> list[tuple[str, str]]:
    """Trading names customers reveal about themselves: 'QuickBuy (a unit of Harbor Freight Movers Pvt Ltd)'
    or 'we trade as QuickBuy'. Only names that resolve to exactly one customer are learned."""
    learned = []
    for doc in documents:
        for m in ALIAS_RE.finditer(doc.body):
            owners = identity.customers_in_text(m.group(2))
            if len(owners) == 1:
                learned.append((m.group(1).strip(), next(iter(owners))))
        for m in TRADES_AS_RE.finditer(doc.body):
            found = identity.customers_in_text(doc.body)
            if len(found) == 1:
                learned.append((m.group(1).strip(), next(iter(found))))
    # the sender's own mail domain names the company ('accounts@plastikart.in' signed by a customer)
    by_label = {}
    for doc in documents:
        m = re.search(r"@([A-Za-z0-9.\-]+)", doc.sender or "")
        if not m:
            continue
        parts = [p for p in m.group(1).lower().split(".") if p not in GENERIC_DOMAIN_PARTS]
        if not parts or len(parts[-1]) < 5 or parts[-1] in FREE_MAIL:
            continue
        body = strip_quoted(doc.body)
        found = identity.customers_in_text(body)
        if len(found) == 1:
            cid = next(iter(found))
            # T4: anyone can sign an email with a customer's name. The domain is learned only from an email that
            # also quotes one of that customer's own invoice / PO numbers (knowledge an outsider rarely has).
            if ledger is not None and not _quotes_own_invoice(body, cid, ledger):
                continue
            by_label.setdefault(parts[-1].upper(), set()).add(cid)
    for label, cids in by_label.items():
        if len(cids) == 1 and not identity.keys.get(alnum(label)):
            learned.append((label, next(iter(cids))))
    for name, cid in learned:
        identity.add(name, cid)
    return learned


def _quotes_own_invoice(body: str, cid: str, ledger) -> bool:
    norm = alnum(body)
    for inv in ledger.invoices.values():
        if inv.customer_id != cid:
            continue
        if (inv.invno_norm and len(inv.invno_norm) >= 5 and inv.invno_norm in norm) or \
                (inv.po_norm and len(inv.po_norm) >= 5 and inv.po_norm in norm):
            return True
    return False


GENERIC_DOMAIN_PARTS = {"com", "in", "co", "net", "org", "example", "biz", "info", "io", "mail", "www", "ac", "gov", "edu"}
FREE_MAIL = {"gmail", "yahoo", "outlook", "hotmail", "rediffmail", "icloud", "protonmail", "zoho", "live", "aol"}


def resolve_supersession(claims: list[Claim]):
    """A correction from the same customer about the same payment voids earlier claims' references."""
    by_cust = {}
    for c in sorted(claims, key=lambda c: (c.email_date or date.min, c.source)):
        for cid in c.customer_ids:
            by_cust.setdefault(cid, []).append(c)
    for lst in by_cust.values():
        for i, later in enumerate(lst):
            if not (later.correction or later.retracts_previous):
                continue
            if later.retracts_previous:
                prior = [e for e in lst[:i] if e.email_date and later.email_date
                         and 0 <= (later.email_date - e.email_date).days <= 7 and e.status == "paid"]
                if prior:
                    prior[-1].superseded = True          # the sender withdrew its last statement
                    if later.status == "none" and later.refs:
                        later.status = "paid"            # "the payment was for X": same payment, new reference
            for earlier in lst[:i]:
                same_payment = (later.utr and later.utr == earlier.utr) or (
                    later.amount and earlier.amount and abs(later.amount - earlier.amount) <= max(
                        later.amount_tolerance, earlier.amount_tolerance))
                if same_payment and earlier.email_date and later.email_date \
                        and 0 <= (later.email_date - earlier.email_date).days <= 30:
                    earlier.superseded = True
