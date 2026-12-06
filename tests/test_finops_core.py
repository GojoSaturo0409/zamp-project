"""Layer 1 (unit) + Layer 2 (property) tests for the financial core: money, ledger invariants, events, policy,
evidence, memory. Property tests use seeded random generation (no extra dependency), 200-500 cases each."""

import json
import os
import random
import sys
import unittest
from datetime import date
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from finops_helpers import T, fresh, inv, pay, plan  # noqa: E402

from finops import events as ev  # noqa: E402
from finops.domain import IllegalTransition, JournalEntry, JournalLine, PaymentLifecycle  # noqa: E402
from finops.evidence import Fact, FactKind, Provenance, resolve  # noqa: E402
from finops.ledger import PeriodLocked, PlanRejected  # noqa: E402
from finops.messaging import AggregateSequencer, Dispatcher, Inbox  # noqa: E402
from finops.money import Currency, CurrencyError, Money  # noqa: E402
from finops.policy import Level, PolicyConfig, PolicyEngine, Principal  # noqa: E402
from finops.store import InvariantViolation  # noqa: E402

SYS = Principal("system:reconciler", "system", T, frozenset({"reconcile"}))
AGENT = Principal("agent:investigator", "agent", T, frozenset({"read", "propose"}), model="m")
HUMAN = Principal("human:alice", "human", T, frozenset({"approve"}))


class MoneyTests(unittest.TestCase):
    def test_precision_per_currency(self):
        self.assertEqual(Money.parse("1234.5", "JPY").minor, 1234)      # half-even: 1234.5 -> 1234
        self.assertEqual(Money.parse("1235.5", "JPY").minor, 1236)
        self.assertEqual(Money.parse("1.2345", "KWD").minor, 1234)
        self.assertEqual(Money.parse("1,23,456.78", "INR").minor, 12345678)
        self.assertEqual(Money.parse(0.1, "USD").minor, 10)

    def test_rejects_garbage_and_mixing(self):
        for bad in ("", "abc", "NaN", "inf", "1e999999"):
            with self.assertRaises((ValueError, Exception)):
                Money.parse(bad, "INR")
        with self.assertRaises(CurrencyError):
            Money(1, "INR") + Money(1, "USD")
        with self.assertRaises(CurrencyError):
            Money(1, "XXX")
        with self.assertRaises(TypeError):
            Money(1.5, "INR")

    def test_convert_needs_positive_rate(self):
        self.assertEqual(Money(100_00, "USD").convert("83.1234", "INR").minor, 8312_34)
        for r in ("0", "-1", "nan"):
            with self.assertRaises(ValueError):
                Money(1, "USD").convert(r, "INR")

    def test_property_allocate_conserves_and_is_fair(self):
        rng = random.Random(1)
        for _ in range(500):
            amt = rng.randint(-10**9, 10**9)
            w = [rng.randint(0, 1000) for _ in range(rng.randint(1, 9))]
            if sum(w) == 0:
                w[0] = 1
            parts = Money(amt, "INR").allocate(w)
            self.assertEqual(sum(p.minor for p in parts), amt)
            for p, wi in zip(parts, w):
                self.assertLessEqual(abs(p.minor - amt * wi / sum(w)), 1)

    def test_property_parse_roundtrip(self):
        rng = random.Random(2)
        for _ in range(500):
            ccy = rng.choice(Currency.supported())
            m = Money(rng.randint(-10**12, 10**12), ccy)
            self.assertEqual(Money.parse(str(m.to_decimal()), ccy), m)


class LedgerInvariantTests(unittest.TestCase):
    def setUp(self):
        self.p = fresh()
        pay(self.p, "P1", 100_00)
        inv(self.p, "I1", 60_00)
        inv(self.p, "I2", 60_00)

    def test_db_rejects_payment_over_allocation_even_bypassing_service(self):
        self.p.ledger.commit_plan(T, plan("d1", [("P1", "I1", 60_00, 60_00)]), "sys", date(2026, 8, 10))
        with self.assertRaises(InvariantViolation):
            self.p.ledger.commit_plan(T, plan("d2", [("P1", "I2", 50_00, 50_00)]), "sys", date(2026, 8, 10))
        # raw SQL bypassing the service is refused by the trigger too
        with self.assertRaises(InvariantViolation):
            with self.p.store.tx() as c:
                c.execute("INSERT INTO allocations VALUES('t1','raw','P1','I2',5000,'INR',5000,'INR',NULL,NULL,'x','2026-08','now')")
        self.assertEqual(self.p.ledger.check_invariants(T), [])

    def test_invoice_over_settlement_and_cross_entity_and_currency(self):
        pay(self.p, "P2", 100_00)
        with self.assertRaises(InvariantViolation):
            self.p.ledger.commit_plan(T, plan("d", [("P2", "I1", 70_00, 70_00)]), "sys", date(2026, 8, 10))
        pay(self.p, "PX", 60_00, entity="E2")
        with self.assertRaisesRegex(InvariantViolation, "cross-entity"):
            self.p.ledger.commit_plan(T, plan("dx", [("PX", "I1", 60_00, 60_00)]), "sys", date(2026, 8, 10))
        inv(self.p, "IU", 1_00, currency="USD")
        with self.assertRaisesRegex(InvariantViolation, "1:1"):
            with self.p.store.tx() as c:
                c.execute("INSERT INTO allocations VALUES('t1','r2','P2','I1',5000,'INR',4000,'INR',NULL,NULL,'x','2026-08','now')")

    def test_atomicity_partial_plan_leaves_nothing(self):
        before = self.p.store.q1("SELECT COUNT(*) FROM allocations")[0]
        with self.assertRaises(InvariantViolation):
            self.p.ledger.commit_plan(T, plan("d", [("P1", "I1", 60_00, 60_00), ("P1", "I2", 50_00, 50_00)]), "sys",
                                      date(2026, 8, 10))
        self.assertEqual(self.p.store.q1("SELECT COUNT(*) FROM allocations")[0], before)
        self.assertEqual(self.p.store.q1("SELECT COUNT(*) FROM decisions")[0], 0)

    def test_commit_is_idempotent(self):
        pl = plan("d1", [("P1", "I1", 60_00, 60_00)])
        a = self.p.ledger.commit_plan(T, pl, "sys", date(2026, 8, 10))
        b = self.p.ledger.commit_plan(T, pl, "sys", date(2026, 8, 10))
        self.assertFalse(a["already"])
        self.assertTrue(b["already"])
        self.assertEqual(self.p.store.q1("SELECT COUNT(*) FROM allocations")[0], 1)

    def test_append_only_tables(self):
        self.p.ledger.commit_plan(T, plan("d1", [("P1", "I1", 60_00, 60_00)]), "sys", date(2026, 8, 10))
        for sql in ("UPDATE allocations SET pay_minor=1", "DELETE FROM allocations", "DELETE FROM events",
                    "UPDATE events SET payload='{}'", "DELETE FROM audit_log", "UPDATE payments SET amount_minor=1",
                    "UPDATE invoices SET amount_minor=1"):
            with self.assertRaises(Exception, msg=sql):
                with self.p.store.tx() as c:
                    c.execute(sql)

    def test_audit_chain_detects_tampering_outside_triggers(self):
        self.p.ledger.commit_plan(T, plan("d1", [("P1", "I1", 60_00, 60_00)]), "sys", date(2026, 8, 10))
        self.assertTrue(self.p.store.verify_audit_chain()[0])
        c = self.p.store.conn
        c.execute("DROP TRIGGER audit_immutable_u")          # an insider with DB access
        c.execute("UPDATE audit_log SET actor='someone-else' WHERE seq=2")
        ok, seq = self.p.store.verify_audit_chain()
        self.assertFalse(ok)
        self.assertEqual(seq, 2)

    def test_fee_adjustment_and_journal_balanced(self):
        self.p.ledger.commit_plan(T, plan("d1", [("P1", "I1", 59_00, 59_00)], [("I1", "bank_fee", -1_00, "fee")]), "sys",
                                  date(2026, 8, 10))
        self.assertEqual(self.p.ledger.invoice_state(T, "I1"), "settled")
        je = self.p.store.q1("SELECT lines FROM journal_entries")
        lines = [JournalLine(**x) for x in json.loads(je[0])]
        self.assertTrue(JournalEntry("x", lines, "").check_balanced())
        self.assertIn("6105 bank charges", [ln.account for ln in lines])

    def test_unbalanced_journal_is_rejected(self):
        with self.assertRaises(ValueError):
            JournalEntry("x", [JournalLine("a", 100, 0, "INR"), JournalLine("b", 0, 99, "INR")], "").check_balanced()

    def test_reversal_compensates_and_reopens(self):
        self.p.ledger.commit_plan(T, plan("d1", [("P1", "I1", 59_00, 59_00)], [("I1", "bank_fee", -1_00, "fee")]), "sys",
                                  date(2026, 8, 10))
        r = self.p.ledger.reverse_payment(T, "P1", "R1", "returned", date(2026, 8, 12))
        self.assertEqual(len(r["reversed_allocations"]), 1)
        self.assertEqual(self.p.ledger.invoice_state(T, "I1"), "open")
        self.assertEqual(self.p.ledger.open_minor(T, "I1"), 60_00)           # fee adjustment compensated too
        again = self.p.ledger.reverse_payment(T, "P1", "R1", "returned", date(2026, 8, 12))
        self.assertTrue(again["already"])
        with self.assertRaises(InvariantViolation):                          # reversed payment takes nothing new
            self.p.ledger.commit_plan(T, plan("d2", [("P1", "I2", 10_00, 10_00)]), "sys", date(2026, 8, 13))
        self.assertEqual(self.p.ledger.check_invariants(T), [])

    def test_period_lock(self):
        self.p.ledger.commit_plan(T, plan("d1", [("P1", "I1", 60_00, 60_00)]), "sys", date(2026, 8, 10))
        self.p.ledger.lock_period(T, "E1", "2026-08", "human:controller")
        with self.assertRaises(PeriodLocked):
            self.p.ledger.commit_plan(T, plan("d2", [("P1", "I2", 40_00, 40_00)]), "sys", date(2026, 8, 20))
        # a bank reversal after close keeps August history and books into September
        r = self.p.ledger.reverse_payment(T, "P1", "R9", "recall", date(2026, 9, 2))
        self.assertTrue(r["touched_locked_period"])
        self.assertEqual(self.p.store.q1("SELECT period FROM allocations")[0], "2026-08")
        self.assertEqual(self.p.store.q1("SELECT period FROM allocation_reversals")[0], "2026-09")
        with self.assertRaises(PeriodLocked):
            self.p.ledger.reverse_payment(T, "P1", "R10", "x", date(2026, 8, 30))

    def test_credit_note_cannot_undercut_allocations(self):
        self.p.ledger.commit_plan(T, plan("d1", [("P1", "I1", 60_00, 60_00)]), "sys", date(2026, 8, 10))
        with self.assertRaises(InvariantViolation):
            self.p.ledger.adjust_invoice(T, "I1", "credit_note", -10_00, "late CN", date(2026, 8, 11), "human:a", "cn1")
        self.assertTrue(self.p.ledger.adjust_invoice(T, "I2", "credit_note", -10_00, "CN", date(2026, 8, 11), "human:a", "cn2"))
        self.assertEqual(self.p.ledger.open_minor(T, "I2"), 50_00)

    def test_plan_shape_rejections(self):
        for bad in (plan("e", []), plan("e", [("P1", "I1", 0, 0)]), plan("e", [("P1", "I1", 1, 1), ("P1", "I1", 1, 1)]),
                    plan("e", [], [("I1", "free_money", -1, "x")])):
            with self.assertRaises(PlanRejected):
                self.p.ledger.commit_plan(T, bad, "sys", date(2026, 8, 10))

    def test_property_random_operations_never_break_invariants(self):
        """Random interleavings of commits, reversals, adjustments; DB must refuse every bad one."""
        rng = random.Random(7)
        p = fresh()
        for k in range(15):
            pay(p, f"P{k}", rng.randint(1, 50) * 1000)
            inv(p, f"I{k}", rng.randint(1, 50) * 1000)
        refused = 0
        for n in range(300):
            op = rng.random()
            try:
                if op < 0.7:
                    lines = []
                    for _ in range(rng.randint(1, 3)):
                        a = rng.randint(1, 30) * 500
                        lines.append((f"P{rng.randint(0, 14)}", f"I{rng.randint(0, 14)}", a, a))
                    lines = list({(x[0], x[1]): x for x in lines}.values())
                    p.ledger.commit_plan(T, plan(f"d{n}", lines), "sys", date(2026, 8, 10))
                elif op < 0.85:
                    p.ledger.reverse_payment(T, f"P{rng.randint(0, 14)}", f"r{n}", "x", date(2026, 8, 11))
                else:
                    p.ledger.adjust_invoice(T, f"I{rng.randint(0, 14)}", rng.choice(["credit_note", "debit_note"]),
                                            rng.choice([-1, 1]) * rng.randint(1, 20) * 500, "x", date(2026, 8, 11), "h", f"a{n}")
            except (InvariantViolation, PlanRejected):
                refused += 1
            self.assertEqual(p.ledger.check_invariants(T), [], f"after op {n}")
        self.assertGreater(refused, 20)          # the generator really did attempt bad operations


class EventTests(unittest.TestCase):
    def test_envelope_validation_and_versioning(self):
        e = ev.make("PaymentConfirmed", T, "P1", {"payment_id": "P1"}, "bank")
        self.assertEqual(ev.from_json(e.to_json()).idempotency_key, e.idempotency_key)
        for bad in ('{"x":1}', "not json", e.to_json().replace('"PaymentConfirmed"', '"Nope"')):
            with self.assertRaises(ev.EventSchemaError):
                ev.from_json(bad)
        newer = json.loads(e.to_json())
        newer["schema_version"] = 99
        with self.assertRaises(ev.EventSchemaError):
            ev.from_json(json.dumps(newer))
        with self.assertRaises(ev.EventSchemaError):
            ev.make("PaymentConfirmed", T, "P1", {}, "bank")

    def test_upcast_v1(self):
        v, pl = ev.upcast("BankTransactionImported", 1, {"payment_id": "P", "amount_minor": 1, "currency": "INR",
                                                         "date": "2026-01-01", "account_id": "A"})
        self.assertEqual((v, pl["value_date"], pl["status"]), (2, "2026-01-01", "booked"))
        with self.assertRaises(ev.EventSchemaError):
            ev.upcast("BankTransactionImported", 1, {"payment_id": "P"})

    def test_duplicate_event_and_inbox_idempotency(self):
        p = fresh()
        pay(p, "P1", 100)
        pay(p, "P1", 100)
        self.assertEqual(p.store.q1("SELECT COUNT(*) FROM events WHERE event_type='BankTransactionImported'")[0], 1)
        seen = []
        row = p.store.events(T)[0]
        ib = Inbox(p.store, "projector")
        self.assertTrue(ib.handle(row, lambda c, e: seen.append(e["event_id"])))
        self.assertFalse(ib.handle(row, lambda c, e: seen.append(e["event_id"])))
        self.assertEqual(len(seen), 1)

    def test_failing_consumer_dead_letters_without_undoing_business_state(self):
        p = fresh()
        pay(p, "P1", 100_00)
        inv(p, "I1", 100_00)
        p.ledger.commit_plan(T, plan("d1", [("P1", "I1", 100_00, 100_00)]), "sys", date(2026, 8, 10))
        d = Dispatcher(p.store, max_attempts=3)
        got = []

        def flaky_notifier(c, e):
            raise ConnectionError("smtp down")
        d.subscribe("notifier", flaky_notifier)
        d.subscribe("projector", lambda c, e: got.append(e["event_type"]))
        for _ in range(4):
            d.run_once(now=1e12)
        self.assertGreater(p.store.q1("SELECT COUNT(*) FROM dead_letters WHERE consumer='notifier'")[0], 0)
        self.assertEqual(p.ledger.invoice_state(T, "I1"), "settled")          # reconciliation stands
        self.assertEqual(sorted(got), sorted(r["event_type"] for r in p.store.events(T)))   # each event exactly once
        d.subscribe("notifier", lambda c, e: None)                           # fixed
        self.assertGreater(d.replay_dead_letters("notifier"), 0)
        self.assertEqual(d.replay_dead_letters("notifier"), 0)

    def test_replay_is_stable(self):
        p = fresh()
        for k in range(5):
            pay(p, f"P{k}", 100 * (k + 1))
        totals = []
        for name in ("proj_a", "proj_b"):
            acc = []
            Dispatcher(p.store).replay(name, T, lambda c, e: acc.append(e["payload"].get("amount_minor", 0)))
            totals.append(sum(acc))
        self.assertEqual(totals[0], totals[1])
        self.assertEqual(totals[0], 1500)

    def test_out_of_order_and_stale(self):
        seq, applied = AggregateSequencer(), []
        mk = lambda v: {"aggregate_id": "P1", "aggregate_version": v}  # noqa: E731
        self.assertEqual(seq.offer(mk(2), applied.append), ["parked"])
        self.assertEqual(seq.offer(mk(1), applied.append), ["applied", "applied"])
        self.assertEqual(seq.offer(mk(1), applied.append), ["stale"])
        self.assertEqual([e["aggregate_version"] for e in applied], [1, 2])


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.pe = PolicyEngine()

    def test_llm_never_authorises_transfers(self):
        cfg = PolicyConfig(external_actions_allowlist=frozenset({"initiate_payment"}),
                           external_max_amount_minor={"INR": 10**12})
        pe = PolicyEngine(cfg)
        for action in ("initiate_payment", "change_beneficiary", "refund"):
            v = pe.evaluate(AGENT, action, {"amount_minor": 1, "currency": "INR", "approved_by": "human:bob"})
            self.assertEqual(v.outcome, "deny", action)
        # even a human needs a *different* approver
        self.assertEqual(pe.evaluate(HUMAN, "initiate_payment", {"amount_minor": 1, "currency": "INR",
                                                                 "proposed_by": "human:alice", "approved_by": "human:alice"}).outcome,
                         "needs_approval")
        self.assertEqual(pe.evaluate(HUMAN, "initiate_payment", {"amount_minor": 1, "currency": "INR",
                                                                 "proposed_by": "human:alice", "approved_by": "human:bob"}).outcome,
                         "allow")
        self.assertEqual(self.pe.evaluate(HUMAN, "initiate_payment", {"amount_minor": 1, "currency": "INR",
                                                                      "approved_by": "human:bob"}).outcome, "deny")
        for approver in ("agent:inv", "bob", None):          # an unverified approver string is not an approval
            self.assertNotEqual(pe.evaluate(HUMAN, "initiate_payment", {"amount_minor": 1, "currency": "INR",
                                                                        "proposed_by": "human:alice",
                                                                        "approved_by": approver}).outcome, "allow")

    def test_autonomy_bounds(self):
        ok = {"confidence": 0.99, "amount_minor": 1000_00, "currency": "INR", "adjustments": [], "tenant_id": T}
        self.assertTrue(self.pe.evaluate(SYS, "commit_allocation", ok).allowed)
        for k in ("tenant_id", "currency", "amount_minor", "confidence"):      # omitted context never skips a check
            self.assertEqual(self.pe.evaluate(SYS, "commit_allocation", {x: v for x, v in ok.items() if x != k}).outcome,
                             "deny", k)
        self.assertFalse(self.pe.evaluate(SYS, "commit_allocation", {**ok, "fx_gap_minor": 50_00,
                                                                     "invoice_total_minor": 1000_00}).allowed)
        self.assertFalse(self.pe.evaluate(AGENT, "commit_allocation", ok).allowed)
        for patch in ({"confidence": 0.5}, {"amount_minor": 10**12}, {"suspect": True}, {"period_locked": True},
                      {"currency": "JPY"}, {"adjustments": [{"kind": "tds", "amount_minor": -100}]},
                      {"adjustments": [{"kind": "bank_fee", "amount_minor": -10**8}]}, {"unapplied_remainder_minor": 5}):
            self.assertFalse(self.pe.evaluate(SYS, "commit_allocation", {**ok, **patch}).allowed, patch)
        self.assertEqual(self.pe.evaluate(SYS, "commit_allocation", {**ok, "tenant_id": "other"}).outcome, "deny")
        self.assertEqual(self.pe.evaluate(SYS, "post_journal", {}).outcome, "needs_approval")
        self.assertEqual(self.pe.evaluate(SYS, "teleport_money", {}).outcome, "deny")
        capped = PolicyEngine(PolicyConfig(max_level=Level.RECOMMEND))
        self.assertFalse(capped.evaluate(SYS, "commit_allocation", ok).allowed)

    def test_state_machine(self):
        PaymentLifecycle.check("pending", "booked")
        with self.assertRaises(IllegalTransition):
            PaymentLifecycle.check("reversed", "booked")


class EvidenceAndMemoryTests(unittest.TestCase):
    def _f(self, v, kind, src, **kw):
        return Fact("payment:B1", "invoice_ref", v, kind, Provenance(src, document_id=src), **kw)

    def test_resolution_is_not_latest_wins(self):
        r = resolve([self._f("I1", FactKind.DOCUMENT_CLAIM, "e1", at="2026-08-01"),
                     self._f("I2", FactKind.DOCUMENT_CLAIM, "e2", at="2026-08-05")])
        self.assertEqual(r.status, "conflicted")
        r = resolve([self._f("I1", FactKind.DOCUMENT_CLAIM, "e1"), self._f("I2", FactKind.DOCUMENT_CLAIM, "e2",
                                                                         superseded_by=None, validation="invalid")])
        self.assertEqual((r.value, r.status), ("I1", "agreed"))
        r = resolve([self._f("I9", FactKind.LLM_CLAIM, "scan")])
        self.assertEqual(r.status, "unsupported")
        r = resolve([self._f("I9", FactKind.LLM_CLAIM, "scan"), self._f("I1", FactKind.SOURCE, "bank")])
        self.assertEqual((r.value, r.status), ("I1", "resolved"))
        r = resolve([self._f("I1", FactKind.DOCUMENT_CLAIM, "a"), self._f("I1", FactKind.DOCUMENT_CLAIM, "b"),
                     self._f("I2", FactKind.DOCUMENT_CLAIM, "c")])
        self.assertEqual((r.value, r.status), ("I1", "resolved"))

    def test_memory_poisoning_resistance(self):
        p = fresh()
        m = p.memory
        for k in range(10):            # a flood of model/document claims never verifies a fact
            m.observe(T, "customer:C1", "alias_of", "QBUY", "model", f"scan{k}")
            m.observe(T, "customer:C1", "alias_of", "QBUY", "document", f"email{k}")
        self.assertEqual(m.verified_aliases(T), {})
        m.observe(T, "customer:C1", "alias_of", "QBUY", "human_confirmed", "ex:1", by="human:a")
        self.assertEqual(m.observe(T, "customer:C1", "alias_of", "QBUY", "human_confirmed", "ex:1", by="human:a")
                         .get("duplicate_source"), True)           # same confirmation twice is one confirmation
        self.assertEqual(m.verified_aliases(T), {})
        m.observe(T, "customer:C1", "alias_of", "QBUY", "human_confirmed", "ex:2", by="human:b")
        self.assertEqual(m.verified_aliases(T), {"C1": ["QBUY"]})
        # a human-confirmed contradiction (QBUY is another customer) disputes the verified fact
        m.observe(T, "customer:C2", "alias_of", "QBUY", "human_confirmed", "ex:3", by="human:c")
        self.assertEqual(m.verified_aliases(T), {})
        with self.assertRaises(ValueError):
            m.observe(T, "customer:C1", "always_pays_everything", "x", "human_confirmed", "ex:4")
        self.assertEqual(p.memory.verified_aliases("other-tenant"), {})


if __name__ == "__main__":
    unittest.main()
