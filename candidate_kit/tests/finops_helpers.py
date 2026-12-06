"""Shared builders for finops tests: a fresh platform on a temp DB with a tiny ledger."""

import os
import sys
import tempfile
from datetime import date

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if KIT not in sys.path:
    sys.path.insert(0, KIT)

from finops.app import Platform  # noqa: E402
from finops.domain import AdjustmentLine, AllocationLine, AllocationPlan, CanonicalPayment  # noqa: E402

T = "t1"


def fresh(**kw):
    d = tempfile.mkdtemp(prefix="finops_t_")
    p = Platform(os.path.join(d, "f.db"), **kw)
    p.ledger.register_entity(T, "E1", "INR", "IN")
    p.ledger.register_entity(T, "E2", "INR", "IN")
    return p


def pay(p, pid, amount_minor, day=date(2026, 8, 10), entity="E1", currency="INR", ref="", status="booked", source="test",
        tenant=T):
    cp = CanonicalPayment(pid, f"ACC-{entity}", entity, currency, amount_minor, day, day, status, "PAYER", ref, "", source)
    return p.ledger.import_payment(tenant, cp, payment_id=pid)


def inv(p, iid, amount_minor, cust="C1", entity="E1", currency="INR", tenant=T):
    return p.ledger.import_invoice(tenant, iid, entity, cust, currency, amount_minor, date(2026, 7, 1), date(2026, 8, 1))


def plan(did, lines, adjs=()):
    return AllocationPlan(did, [AllocationLine(*ln) for ln in lines], [AdjustmentLine(*a) for a in adjs], 0.99, "test")
