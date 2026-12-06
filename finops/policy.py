"""Policy & Decision service: deterministic, outside every model. Bounded autonomy by action and risk.

Levels: 0 observe, 1 extract, 2 recommend, 3 autonomous low-risk (reversible), 4 controlled accounting posting,
5 external financial actions (payments, beneficiary changes). Level 5 is disabled unless a policy explicitly
allow-lists it, and even then needs a human approver distinct from the proposer. A model-originated
principal can never authorise a Level-5 action, whatever the configuration says.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum


class Level(IntEnum):
    OBSERVE = 0
    EXTRACT = 1
    RECOMMEND = 2
    AUTONOMOUS = 3
    ACCOUNTING = 4
    EXTERNAL = 5


ACTION_LEVEL = {
    "ingest": Level.OBSERVE, "extract": Level.EXTRACT, "propose_allocation": Level.RECOMMEND,
    "create_exception": Level.RECOMMEND, "commit_allocation": Level.AUTONOMOUS,
    "book_adjustment": Level.AUTONOMOUS, "post_journal": Level.ACCOUNTING, "write_off": Level.ACCOUNTING,
    "lock_period": Level.ACCOUNTING, "initiate_payment": Level.EXTERNAL, "change_beneficiary": Level.EXTERNAL,
    "refund": Level.EXTERNAL, "send_customer_email": Level.AUTONOMOUS,
}
REVERSIBLE = {"commit_allocation", "book_adjustment", "create_exception", "propose_allocation", "extract", "ingest"}


@dataclass(frozen=True)
class Principal:
    id: str
    kind: str                         # system | agent | human | integration
    tenant_id: str
    roles: frozenset = frozenset()
    model: str | None = None          # set for agent principals


@dataclass
class PolicyConfig:
    max_level: Level = Level.AUTONOMOUS
    min_confidence: float = 0.864                 # from the price-sheet break-even; recon already applies it
    max_auto_amount_minor: dict = field(default_factory=lambda: {"INR": 50_00_000_00, "USD": 50_000_00,
                                                                 "EUR": 50_000_00, "GBP": 40_000_00})
    max_auto_adjustment_minor: dict = field(default_factory=lambda: {"INR": 5_000_00, "USD": 60_00, "EUR": 60_00,
                                                                     "GBP": 50_00})
    max_adjustment_fraction: float = 0.025        # of the invoices settled
    auto_adjustment_kinds: frozenset = frozenset({"bank_fee", "gateway_fee"})   # TDS/discount/deduction -> human
    blocked_customers: frozenset = frozenset()    # risk holds
    high_risk_customers: frozenset = frozenset()  # recommend only
    allowed_currencies: frozenset = frozenset({"INR", "USD", "EUR", "GBP"})
    external_actions_allowlist: frozenset = frozenset()     # empty: Level 5 off
    external_max_amount_minor: dict = field(default_factory=dict)
    post_journals: bool = False                   # Level 4 off by default
    max_fx_gap_fraction: float = 0.01             # local-currency shortfall on a foreign invoice (bank spread)


@dataclass
class Verdict:
    outcome: str                      # allow | needs_approval | deny
    reasons: list
    level: int

    @property
    def allowed(self):
        return self.outcome == "allow"

    def as_dict(self):
        return {"outcome": self.outcome, "reasons": self.reasons, "level": self.level}


class PolicyEngine:
    def __init__(self, cfg: PolicyConfig | None = None, version="policy-2026.12.1"):
        self.cfg = cfg or PolicyConfig()
        self.version = version

    def evaluate(self, principal: Principal, action: str, ctx: dict) -> Verdict:
        cfg, reasons = self.cfg, []
        level = ACTION_LEVEL.get(action)
        if level is None:
            return Verdict("deny", [f"unknown action {action}"], -1)
        if ctx.get("tenant_id") is not None and ctx["tenant_id"] != principal.tenant_id:
            return Verdict("deny", ["cross-tenant access"], level)

        if level == Level.EXTERNAL:
            if principal.kind == "agent" or principal.model:
                return Verdict("deny", ["a model can never authorise an external financial action"], level)
            if action not in cfg.external_actions_allowlist:
                return Verdict("deny", [f"{action} is not allow-listed (Level 5 disabled by default)"], level)
            lim = cfg.external_max_amount_minor.get(ctx.get("currency"), 0)
            if ctx.get("amount_minor", 0) > lim:
                return Verdict("deny", [f"amount above external limit {lim}"], level)
            approver = ctx.get("approved_by")
            if not isinstance(approver, str) or not approver.startswith("human:") or approver == ctx.get("proposed_by") \
                    or approver == principal.id or not ctx.get("proposed_by"):
                return Verdict("needs_approval", ["needs an approver distinct from the proposer (segregation of duties)"], level)
            return Verdict("allow", ["allow-listed, within limit, independently approved"], level)

        if level > cfg.max_level or (level == Level.ACCOUNTING and not cfg.post_journals):
            return Verdict("needs_approval", [f"{action} needs level {int(level)}, autonomy capped at {int(cfg.max_level)}"],
                           level)
        if principal.kind == "agent" and level >= Level.AUTONOMOUS:
            return Verdict("needs_approval", ["agents propose; deterministic services commit"], level)

        if action in ("commit_allocation", "book_adjustment"):
            missing = [k for k in ("tenant_id", "currency", "amount_minor", "confidence") if ctx.get(k) is None]
            if missing:
                return Verdict("deny", [f"policy context missing {missing}"], level)
            ccy = ctx.get("currency")
            if ccy not in cfg.allowed_currencies:
                reasons.append(f"currency {ccy} not enabled for autonomous allocation")
            if ctx.get("customer_id") in cfg.blocked_customers:
                return Verdict("deny", ["customer on risk hold"], level)
            if ctx.get("customer_id") in cfg.high_risk_customers:
                reasons.append("high-risk customer: recommend only")
            if ctx.get("confidence", 0) < cfg.min_confidence:
                reasons.append(f"confidence {ctx.get('confidence', 0):.3f} < {cfg.min_confidence}")
            if ctx.get("amount_minor", 0) > cfg.max_auto_amount_minor.get(ccy, 0):
                reasons.append("amount above autonomous limit")
            adj = ctx.get("adjustments", [])
            adj_total = sum(-a["amount_minor"] for a in adj if a["amount_minor"] < 0)
            for a in adj:
                if a["kind"] not in cfg.auto_adjustment_kinds:
                    reasons.append(f"adjustment {a['kind']} needs a human")
            if adj_total > cfg.max_auto_adjustment_minor.get(ctx.get("invoice_currency", ccy), 0):
                reasons.append("adjustment above autonomous limit")
            if ctx.get("invoice_total_minor") and adj_total > cfg.max_adjustment_fraction * ctx["invoice_total_minor"]:
                reasons.append("adjustment fraction above limit")
            gap = ctx.get("fx_gap_minor", 0)
            if ctx.get("invoice_total_minor") and abs(gap) > cfg.max_fx_gap_fraction * ctx["invoice_total_minor"]:
                reasons.append(f"FX difference {gap} beyond the {cfg.max_fx_gap_fraction:.1%} spread")
            if ctx.get("period_locked"):
                reasons.append("accounting period locked")
            if ctx.get("suspect"):
                reasons.append("payment flagged suspect (possible reversal/duplicate)")
            if ctx.get("unapplied_remainder_minor", 0) > 0:
                reasons.append("plan leaves unapplied cash (overpayment)")
            if reasons:
                return Verdict("needs_approval", reasons, level)
            return Verdict("allow", ["within confidence, amount, adjustment and period limits"], level)
        return Verdict("allow", [f"{action} at level {int(level)}"], level)
