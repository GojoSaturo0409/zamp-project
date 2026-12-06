"""Amount fit: can these bank credits pay these invoices, and how?

Each settlement behaviour is a Strategy with one question: "is the received INR amount
explained by this behaviour for these invoices on this date?". Strategies are registered in
order of strictness and the first that explains the amount wins, so a deduction is never
explained twice (a gateway fee and a bank fee are alternatives, not cumulative).
"""

from dataclasses import dataclass
from datetime import date

from .config import Config
from .ledger import Ledger
from .model import Invoice

FIT_RULES = []


def register(cls):
    FIT_RULES.append(cls())
    return cls


@dataclass
class Expected:
    lo: int          # lowest plausible INR receipt before any deduction (FX spread included)
    hi: int          # highest plausible INR receipt
    fx: bool


def expected_inr(invoices: list[Invoice], on: date, ledger: Ledger, cfg: Config) -> Expected | None:
    lo = hi = 0
    fx = False
    for inv in invoices:
        if inv.currency == "INR":
            lo += inv.amount
            hi += inv.amount
            continue
        rates = ledger.fx_rates(inv.currency, on, cfg.tol.fx_rate_day_slack)
        if not rates:
            return None
        fx = True
        lo += int(inv.amount * min(rates) * (1 - cfg.tol.fx_spread_max_fraction))
        hi += int(inv.amount * max(rates) * (1 + cfg.tol.fx_upper_slack_fraction)) + 1
    return Expected(lo, hi, fx)


class FitRule:
    name = ""

    def applies(self, received: int, exp: Expected, gateway: bool, cfg: Config) -> bool:
        raise NotImplementedError


@register
class ExactFit(FitRule):
    name = "exact"

    def applies(self, received, exp, gateway, cfg):
        return not exp.fx and abs(received - exp.hi) <= 1


@register
class FxFit(FitRule):
    name = "fx"

    def applies(self, received, exp, gateway, cfg):
        return exp.fx and exp.lo - cfg.tol.bank_fee_max_paise <= received <= exp.hi


@register
class BankFeeFit(FitRule):
    name = "fee"

    def applies(self, received, exp, gateway, cfg):
        return not exp.fx and exp.hi - cfg.tol.bank_fee_max_paise <= received < exp.hi


@register
class GatewayFit(FitRule):
    name = "gateway"

    def applies(self, received, exp, gateway, cfg):
        return gateway and int(exp.lo * (1 - cfg.tol.gateway_max_fraction)) - 1 <= received < exp.hi


def amount_fit(received: int, invoices: list[Invoice], on: date, gateway: bool, ledger: Ledger,
               cfg: Config) -> str | None:
    exp = expected_inr(invoices, on, ledger, cfg)
    if exp is None:
        return None
    for rule in FIT_RULES:
        if rule.applies(received, exp, gateway, cfg):
            return rule.name
    return None


def max_deduction(gateway: bool, cfg: Config, total: int) -> int:
    """Largest shortfall any rule could explain: used to prune subset search."""
    d = cfg.tol.bank_fee_max_paise + int(total * cfg.tol.fx_spread_max_fraction) + 1
    if gateway:
        d = max(d, int(total * cfg.tol.gateway_max_fraction) + 1)
    return d


def fit_lines(lines, invoices: list[Invoice], ledger: Ledger, cfg: Config) -> str | None:
    """Fit for one or more bank lines. Foreign-currency invoices paid in several INR credits are checked
    line by line at each line's own rate (each transfer is converted on its own day)."""
    gateway = any(b.gateway for b in lines)
    last = max(b.date for b in lines)
    total = sum(b.amount for b in lines)
    currencies = {inv.currency for inv in invoices}
    if len(lines) > 1 and currencies == {"INR"} and not gateway:
        exp = expected_inr(invoices, last, ledger, cfg)
        if exp and abs(total - exp.hi) <= 1:
            return "exact"
        # each transfer can lose its own bank fee
        if exp and exp.hi - cfg.tol.bank_fee_max_paise * len(lines) <= total < exp.hi:
            return "fee"
        return None
    if len(lines) == 1 or currencies == {"INR"} or len(currencies) > 1:
        return amount_fit(total, invoices, last, gateway, ledger, cfg)
    cur = next(iter(currencies))
    target = sum(inv.amount for inv in invoices)
    lo = hi = 0.0
    for b in lines:
        rates = ledger.fx_rates(cur, b.date, cfg.tol.fx_rate_day_slack)
        if not rates:
            return None
        lo += b.amount / (max(rates) * (1 + cfg.tol.fx_upper_slack_fraction))
        hi += (b.amount + cfg.tol.bank_fee_max_paise) / (min(rates) * (1 - cfg.tol.fx_spread_max_fraction))
    return "fx" if lo - 1 <= target <= hi + 1 else None
