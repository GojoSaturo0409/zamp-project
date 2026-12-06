"""Regression tests for the independent platform review's findings (each reproduced the defect before the fix)."""

import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from finops_helpers import T, fresh, inv, pay, plan  # noqa: E402

from finops.clock import FixedClock  # noqa: E402
from finops.ledger import PeriodLocked  # noqa: E402
from finops.memory import MemoryService  # noqa: E402
from finops.store import ConcurrencyConflict, InvariantViolation  # noqa: E402


class ReviewRegressions(unittest.TestCase):
    def test_r1_fx_group_with_two_payments_conserves_cash(self):
        """CRITICAL: two USD invoices paid by two INR credits; every rupee must be used and each invoice settled by
        cash worth what it settles."""
        p = fresh()
        p.ledger.add_fx_rate(T, "2026-08-01", "USD", "INR", "100", "test")
        pay(p, "PA", 15_000_00)
        pay(p, "PB", 5_000_00, day=date(2026, 8, 11))
        inv(p, "U1", 100_00, currency="USD")
        inv(p, "U2", 100_00, currency="USD")
        pl, meta = p.recon.plan(T, ["PA", "PB"], ["U1", "U2"], "fx", 0.99, [])
        self.assertEqual(sum(ln.pay_minor for ln in pl.lines), 20_000_00)
        by_inv = {}
        for ln in pl.lines:
            by_inv.setdefault(ln.invoice_id, [0, 0])
            by_inv[ln.invoice_id][0] += ln.pay_minor
            by_inv[ln.invoice_id][1] += ln.inv_minor
        self.assertEqual(by_inv, {"U1": [10_000_00, 100_00], "U2": [10_000_00, 100_00]})
        p.ledger.commit_plan(T, pl, "sys", date(2026, 8, 11))
        self.assertEqual(p.ledger.unallocated_minor(T, "PA") + p.ledger.unallocated_minor(T, "PB"), 0)

    def test_r3_fx_shortfall_is_visible_to_policy(self):
        p = fresh()
        p.ledger.add_fx_rate(T, "2026-08-01", "USD", "INR", "100", "test")
        pay(p, "P", 9_000_00)
        inv(p, "U", 100_00, currency="USD")
        pl, meta = p.recon.plan(T, ["P"], ["U"], "fx", 0.99, [])
        self.assertEqual(meta["fx_gap_minor"], 1_000_00)
        from finops.reconciliation import RECONCILER
        from finops.policy import Principal
        v = p.policy.evaluate(Principal(RECONCILER.id, "system", T), "commit_allocation",
                              {**meta, "confidence": 0.99, "tenant_id": T, "adjustments": []})
        self.assertFalse(v.allowed)
        with self.assertRaises(InvariantViolation):       # and the ledger refuses a line off its own rate
            p.ledger.commit_plan(T, plan("bad", [("P", "U", 1_00, 100_00)]), "sys", date(2026, 8, 10))

    def test_r4_payment_currency_is_never_assumed(self):
        p = fresh()
        pay(p, "PU", 100_00, currency="USD")
        inv(p, "I", 100_00)
        pl, meta = p.recon.plan(T, ["PU"], ["I"], "exact", 0.99, [])
        self.assertIsNone(pl)                              # no USD->INR rate: no plan, not a 1:1 guess
        with self.assertRaises(InvariantViolation):
            p.ledger.commit_plan(T, plan("x", [("PU", "I", 1, 100_00)]), "sys", date(2026, 8, 10))

    def test_r2_resolution_is_bound_to_the_reviewed_version(self):
        p = fresh()
        pay(p, "P1", 100_00)
        inv(p, "I1", 100_00)
        inv(p, "I2", 100_00)
        xid = p.exceptions.open(T, "ambiguous_allocation", "group:P1", ["P1"], ["I1"], 100_00, "INR", "x", [],
                                plan("rec:a", [("P1", "I1", 100_00, 100_00)]), 0.6)
        seen = p.store.q1("SELECT version FROM exceptions WHERE exception_id=?", xid)[0]
        p.exceptions.open(T, "ambiguous_allocation", "group:P1", ["P1"], ["I2"], 100_00, "INR", "x", [],
                          plan("rec:b", [("P1", "I2", 100_00, 100_00)]), 0.6)        # a re-run changes it
        with self.assertRaises(ConcurrencyConflict):
            p.exceptions.resolve(T, xid, "human:a", "accept_recommendation", expected_version=seen)
        self.assertEqual(p.store.q1("SELECT COUNT(*) FROM allocations")[0], 0)        # no money moved
        with self.assertRaises(ValueError):
            p.exceptions.resolve(T, xid, "human:a", "accept_recommendation")
        p.exceptions.resolve(T, xid, "human:a", "dismiss")
        with self.assertRaises(ValueError):                                          # dismissed: no commits
            p.exceptions.resolve(T, xid, "human:a", "manual_plan", plan=plan("m", [("P1", "I1", 100_00, 100_00)]))
        self.assertEqual(p.store.q1("SELECT COUNT(*) FROM allocations")[0], 0)

    def test_r5_period_lock_covers_adjustment_only_plans_and_human_reversals(self):
        p = fresh()
        pay(p, "P1", 100_00)
        inv(p, "I1", 100_00)
        p.ledger.commit_plan(T, plan("d1", [("P1", "I1", 90_00, 90_00)], [("I1", "bank_fee", -10_00, "fee")]), "s",
                             date(2026, 8, 10))
        p.ledger.lock_period(T, "E1", "2026-08", "human:c")
        inv(p, "I2", 50_00)
        with self.assertRaises(PeriodLocked):
            p.ledger.commit_plan(T, plan("d2", [], [("I2", "write_off", -50_00, "wo")]), "s", date(2026, 8, 20))
        with self.assertRaises(PeriodLocked):
            p.ledger.reverse_decision(T, "d1", "oops", date(2026, 8, 25), "human:a")
        self.assertEqual(len(p.ledger.reverse_decision(T, "d1", "oops", date(2026, 9, 2), "human:a")), 1)

    def test_r6_overpayment_remainder_is_not_orphaned(self):
        p = fresh()
        pay(p, "P1", 150_00)
        inv(p, "I1", 100_00)
        xid = p.exceptions.open(T, "approval_required", "group:P1", ["P1"], ["I1"], 150_00, "INR", "x", [], None, 0.9)
        r = p.exceptions.resolve(T, xid, "human:a", "manual_plan", plan=plan("m", [("P1", "I1", 100_00, 100_00)]))
        self.assertEqual(r["unapplied"], {"P1": 50_00})
        self.assertTrue(p.store.q1("SELECT 1 FROM exceptions WHERE subject='payment:P1:remainder' AND status='open'"))
        import tempfile
        d = tempfile.mkdtemp()
        p.recon.export(T, d)
        self.assertIn("P1,2026-08-10,PAYER,50.00", open(os.path.join(d, "bank.csv")).read())

    def test_r7_memory_needs_distinct_confirmers_and_weak_evidence_does_not_extend_life(self):
        p = fresh()
        m = p.memory
        m.observe(T, "customer:C1", "alias_of", "QB", "human_confirmed", "ex:1", by="human:a")
        m.observe(T, "customer:C1", "alias_of", "QB", "human_confirmed", "ex:2", by="human:a")
        self.assertEqual(m.verified_aliases(T), {})
        clock = FixedClock(datetime(2026, 1, 1, tzinfo=timezone.utc))
        mm = MemoryService(p.store, ttl_days=30, clock=clock)
        mm.observe(T, "customer:C9", "alias_of", "ZZ", "human_confirmed", "e1", by="human:a")
        mm.observe(T, "customer:C9", "alias_of", "ZZ", "human_confirmed", "e2", by="human:b")
        self.assertEqual(mm.verified_aliases(T), {"C9": ["ZZ"]})
        for k in range(5):
            clock.at += timedelta(days=25)
            mm.observe(T, "customer:C9", "alias_of", "ZZ", "model", f"scan{k}")
        self.assertEqual(mm.verified_aliases(T), {})
        for kind, by in (("external_confirmed", None), ("external_confirmed", "agent:x"), ("human_confirmed", "system:y")):
            with self.assertRaises(PermissionError):
                m.observe(T, "customer:C1", "alias_of", "QB", kind, "forged", by=by)

    def test_r8_heartbeat_detects_takeover(self):
        from finops.workflow import Engine, LeaseLost, Workflow
        p = fresh()
        clock = [0.0]
        holder = {}

        class Long(Workflow):
            name, steps = "long", ["work"]

            def step_work(self, ctx, inp):
                clock[0] += 100
                holder["other"]._acquire(inp["_run_id"])     # lease expired; another worker takes over
                ctx["heartbeat"]()                             # the stale worker learns it before more side effects
                return "should not reach"
        e1 = Engine(p.store, {"long": Long()}, worker_id="A", lease_s=10, clock=lambda: clock[0])
        holder["other"] = Engine(p.store, {"long": Long()}, worker_id="B", lease_s=10, clock=lambda: clock[0])
        with self.assertRaises(LeaseLost):
            e1.run(e1.start(T, "long", {}))


if __name__ == "__main__":
    unittest.main()
