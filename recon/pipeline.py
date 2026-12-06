"""The reconciliation pipeline: an ordered list of stages over a shared context (Template Method).

Adding a behaviour means adding a stage, a fit rule (fit.py) or a candidate generator
(candidates.py); the pipeline itself does not change.
"""

import hashlib
import re
from collections import defaultdict

import time
from dataclasses import dataclass, field

from .assigner import assign
from .bank import classify
from .claims import strip_quoted
from .translate import detect as detect_language, external_translator_from_env, needs_translation
from .candidates import (MatchContext, generate_documented_groups, generate_referenced_groups, generate_single_line,
                         generate_splits, generate_named_splits)
from .claims import ClaimBuilder, learn_aliases, read_documents, resolve_supersession
from .config import Config
from .decision import DecisionPolicy
from .identity import IdentityIndex
from .ledger import Ledger
from .llm_gateway import LLMGateway
from .model import BANK_CUSTOMER
from .scorer import score
from .validate import finalize


@dataclass
class Context:
    data_dir: str
    prices: dict
    llm: object
    cfg: Config
    started: float = field(default_factory=time.time)
    ledger: Ledger = None
    identity: IdentityIndex = None
    policy: DecisionPolicy = None
    documents: list = field(default_factory=list)
    claims: list = field(default_factory=list)
    match: MatchContext = None
    candidates: list = field(default_factory=list)
    result: dict = field(default_factory=lambda: {"matches": [], "needs_review": []})
    log: list = field(default_factory=list)
    timings: dict = field(default_factory=dict)


class Stage:
    name = "stage"

    def run(self, ctx: Context):
        raise NotImplementedError


class LoadLedger(Stage):
    name = "load"

    def run(self, ctx):
        ctx.ledger = Ledger(ctx.data_dir)
        ctx.identity = IdentityIndex(ctx.ledger.customers)
        ctx.policy = DecisionPolicy.from_prices(ctx.prices)


class LearnAliases(Stage):
    """Read customer documents once and learn trading names they reveal, before bank lines are identified."""
    name = "aliases"

    def run(self, ctx):
        ctx.documents = read_documents(ctx.data_dir)
        learned = learn_aliases(ctx.documents, ctx.identity, ctx.ledger)
        if learned:
            ctx.log.append(f"learned aliases: {learned}")


class ClassifyBank(Stage):
    name = "bank"

    def run(self, ctx):
        classify(ctx.ledger, ctx.identity, ctx.cfg)



def _split_by_utr(builder, doc, claim):
    """EM-14: 'UTR 1111 for INV-143 and UTR 4444 for INV-142'. Split the email at each UTR mention and build a
    claim per segment. Used only when every segment names its own, disjoint invoices; otherwise None (one claim)."""
    from .claims import UTR_RE, strip_quoted
    body = strip_quoted(doc.body)
    ms = list(UTR_RE.finditer(body))
    if len({m.group(1) for m in ms}) < 2:
        return None
    lines = [ln for ln in body.strip().splitlines() if ln.strip()]
    tail = []
    for ln in reversed(lines[1:]):
        if re.search(r"\d", ln):
            break
        tail.insert(0, ln)
    signature = "\n".join(tail[-2:])          # sign-off lines (no figures), so each part keeps its sender
    prefix = body[: ms[0].start()]
    parts = []
    for k, m in enumerate(ms):
        end = ms[k + 1].start() if k + 1 < len(ms) else len(body)
        seg = prefix + body[m.start(): end] + "\n" + signature
        parts.append(builder.build(f"{doc.source}#utr{k}", seg, doc.email_date, doc.sender,
                                   hint_customers=claim.customer_ids))
    refs = [p.refs for p in parts]
    if not all(refs) or any(a & b for i, a in enumerate(refs) for b in refs[i + 1:]):
        return None
    return parts

def _sha(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


class ExtractClaims(Stage):
    """Regex on every email; the LLM reads scans (and, rarely, emails regex could not anchor)."""
    name = "claims"

    def run(self, ctx):
        builder = ClaimBuilder(ctx.ledger, ctx.identity, ctx.cfg)
        if not ctx.documents:
            ctx.documents = read_documents(ctx.data_dir)
        claims, jobs, by_job = [], [], {}
        seen_scans, dup_of = {}, {}        # sha256 -> first job id; duplicate job id -> first job id
        settled = self._settled_customers(ctx)
        ext_translator = external_translator_from_env()
        for doc in ctx.documents:
            try:
                c = builder.build(doc.source, doc.body, doc.email_date, doc.sender)
            except Exception as e:  # noqa: BLE001 - one unreadable document must not cost the whole run
                ctx.log.append(f"claims: skipped {doc.source}: {type(e).__name__}")
                continue
            parts = _split_by_utr(builder, doc, c)
            if parts:
                claims.extend(parts)       # EM-14: one email, several transfers -> one claim per transfer
            else:
                claims.append(c)
            for k, path in enumerate(doc.attachments):
                jid = f"{doc.source}#img{k}"
                by_job[jid] = (doc, c)
                if c.customer_ids and c.customer_ids <= settled:
                    ctx.log.append(f"llm: skipped {jid}: every nearby credit of its sender is already unambiguous")
                    continue
                digest = _sha(path)
                if digest and digest in seen_scans:
                    dup_of[jid] = seen_scans[digest]       # the same image attached twice: pay for one read
                    continue
                seen_scans[digest] = jid
                jobs.append((jid, "image", path))
            if needs_translation(doc.body):
                external = ext_translator(strip_quoted(doc.body), detect_language(doc.body)) if ext_translator else None
                if external:
                    try:
                        extra = builder.build(f"{doc.source}:translated", external, doc.email_date, doc.sender,
                                              extractor="external_translate", hint_customers=c.customer_ids)
                        claims.append(extra)
                    except Exception as e:  # noqa: BLE001
                        ctx.log.append(f"claims: skipped translation of {doc.source}: {type(e).__name__}")
                else:
                    jid = f"{doc.source}#translate"
                    jobs.append((jid, "translate", strip_quoted(doc.body)[:4000]))
                    by_job[jid] = (doc, c)
            elif self._needs_text_llm(c, doc):
                jid = f"{doc.source}#text"
                jobs.append((jid, "text", doc.body[:4000]))
                by_job[jid] = (doc, c)
        if jobs and self._llm_worth_it(ctx):
            gateway = LLMGateway(ctx.llm, ctx.cfg.llm, ctx.started)
            texts = gateway.run_batch(jobs)
            for dup, first in dup_of.items():
                if first in texts:
                    texts[dup] = texts[first]
            ctx.log.append(f"llm: {len(texts)}/{len(jobs)} replies, {gateway.failures} failures")
            for jid, text in texts.items():
                doc, email_claim = by_job[jid]
                kind = "llm_image" if "#img" in jid else ("llm_translate" if jid.endswith("#translate") else "llm_text")
                try:
                    extra = builder.build(f"{doc.source}:{kind}", text, doc.email_date, doc.sender, extractor=kind,
                                          hint_customers=email_claim.customer_ids)
                except Exception as e:  # noqa: BLE001 - malformed model output is dropped, not fatal
                    ctx.log.append(f"claims: skipped {jid}: {type(e).__name__}")
                    continue
                if not extra.customer_ids:
                    extra.customer_ids = set(email_claim.customer_ids)
                if extra.status == "none" and kind == "llm_image" and (extra.amount or extra.refs):
                    extra.status = "paid"   # a payment advice is a statement that a payment was made
                claims.append(extra)
        resolve_supersession(claims)
        ctx.claims = claims

    @staticmethod
    def _settled_customers(ctx) -> set:
        """Customers for whom a scan cannot change any decision: every credit from them has exactly one
        same-customer invoice it pays exactly (or within the bank fee), no other credit wants that invoice,
        and they have no other open invoice in the window that a credit could be paying."""
        L, cfg = ctx.ledger, ctx.cfg
        from .model import BANK_CUSTOMER
        fee = cfg.tol.bank_fee_max_paise
        credits = defaultdict(list)
        for b in L.bank.values():
            if b.amount > 0 and b.kind == BANK_CUSTOMER and len(b.identity) == 1 and not b.identity_ambiguous:
                credits[next(iter(b.identity))].append(b)
        settled = set()
        for cid, lines in credits.items():
            open_invs = [i for i in L.by_customer.get(cid, ()) if i.currency == "INR"]
            if len(open_invs) != len(lines):
                continue
            used, ok = set(), True
            for b in lines:
                fits = [i for i in open_invs if b.amount <= i.amount <= b.amount + fee]
                if len(fits) != 1 or fits[0].invoice_id in used:
                    ok = False
                    break
                used.add(fits[0].invoice_id)
            if ok:
                settled.add(cid)
        return settled

    @staticmethod
    def _needs_text_llm(c, doc) -> bool:
        return c.status == "paid" and c.amount is None and not c.refs and not c.utr and not doc.attachments

    @staticmethod
    def _llm_worth_it(ctx) -> bool:
        if ctx.llm is None:
            return False
        # one correct match must be worth several calls under this price sheet
        call_cost = ctx.policy.llm_call_value_inr(ctx.cfg.llm.est_cost_per_image_usd)
        return ctx.policy.correct >= ctx.cfg.llm.min_value_ratio * call_cost


class Match(Stage):
    name = "match"

    def run(self, ctx):
        mc = MatchContext(ctx.ledger, ctx.cfg, ctx.claims)
        mc.deadline = ctx.started + ctx.cfg.run_deadline_s - 30     # leave time to score, assign and validate
        ctx.match = mc
        cands = generate_single_line(mc)
        cands.update(generate_splits(mc))
        for k, c in generate_named_splits(mc).items():
            cands.setdefault(k, c)
        for k, c in generate_referenced_groups(mc).items():
            cands.setdefault(k, c)
        for k, c in generate_documented_groups(mc).items():
            if k in cands:
                cands[k].documented = True
            else:
                cands[k] = c
        cands = list(cands.values())
        for c in cands:
            score(c, mc)
        _equal_subset_ambiguity(cands, mc)
        ctx.candidates = cands
        suspect = {b.txn_id for b in ctx.ledger.bank.values() if b.suspect}
        matches, reviews = assign(cands, ctx.policy, ctx.cfg.w.null_option, suspect)
        ctx.result = finalize(matches, reviews, mc)


DOC_EVIDENCE = ("bank text names", "emails +")


def _documented(c) -> bool:
    return any(e.startswith(DOC_EVIDENCE) and not e.startswith("emails +0.0") for e in c.evidence)


def _equal_subset_ambiguity(cands, mc):
    """WORST_CASES AL-05/AL-15: one credit fits a single invoice exactly and also a batch of the same customer's
    other open invoices exactly, and no document says which. Parsimony favours the single invoice, but not
    enough to bet a wrong match on: both are lifted to the stronger score so neither can be auto-matched."""
    by_line = defaultdict(list)
    for c in cands:
        if len(c.bank_ids) == 1 and c.fit in ("exact", "fee") and c.customer_id and not _documented(c):
            by_line[c.bank_ids[0]].append(c)
    for group in by_line.values():
        for cust in {c.customer_id for c in group}:
            same = [c for c in group if c.customer_id == cust]
            sizes = {len(c.invoice_ids) for c in same}
            if len(same) >= 2 and 1 in sizes and len(sizes) > 1 and \
                    any(c.logit > -1.0 for c in same if len(c.invoice_ids) > 1):
                top = max(c.logit for c in same)
                for c in same:
                    c.logit = top
                    c.evidence.append("an equal-sum batch of other invoices fits too")


DEFAULT_STAGES = (LoadLedger, LearnAliases, ClassifyBank, ExtractClaims, Match)


class Pipeline:
    def __init__(self, stages=DEFAULT_STAGES):
        self.stages = [s() for s in stages]

    def run(self, ctx: Context) -> Context:
        for stage in self.stages:
            t = time.time()
            try:
                stage.run(ctx)
            except Exception as e:  # noqa: BLE001
                # a failing stage must not cost the run: load/bank/match failures are fatal (nothing to match),
                # alias learning and claim extraction degrade to "no document evidence"
                ctx.log.append(f"stage {stage.name} failed: {type(e).__name__}: {e}")
                if stage.name in ("load", "bank", "match"):
                    raise
            ctx.timings[stage.name] = round(time.time() - t, 3)
        return ctx


def build_and_run(data_dir: str, prices: dict, llm, cfg: Config | None = None) -> Context:
    ctx = Context(data_dir=data_dir, prices=prices or {}, llm=llm, cfg=cfg or Config())
    return Pipeline().run(ctx)
