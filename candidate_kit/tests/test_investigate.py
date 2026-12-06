"""Phase 5: the investigation component. Read-only, LLM-free, never invents ids, never posts."""

import copy
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scenario import FakeLLM, Scenario  # noqa: E402

from recon.investigate import investigate, investigate_all  # noqa: E402
from recon.pipeline import build_and_run  # noqa: E402


def run_ctx(s: Scenario):
    folder = tempfile.mkdtemp(prefix="kestrel_inv_")
    try:
        s.write(folder)
        return build_and_run(folder, {}, FakeLLM())
    finally:
        shutil.rmtree(folder, ignore_errors=True)


class Investigate(unittest.TestCase):
    def test_anonymous_credit_equal_to_two_customers_is_unresolved(self):
        s = Scenario(noise=2)
        s.customer("A", "Quill Polymers Pvt Ltd", "QUILL POLYMERS")
        s.customer("B", "Umber Ceramics Pvt Ltd", "UMBER CERAMICS")
        s.invoice("I1", "A", 70800.0, 20)
        s.invoice("I2", "B", 70800.0, 21)
        s.bank_line("B1", 22, "BY CLG 28003502", 70800.0)
        r = investigate(run_ctx(s), "B1")
        self.assertEqual(r["status"], "unresolved")
        self.assertTrue(any("payer identity" in m for m in r["missing"]))
        self.assertTrue(any("separates" in m for m in r["missing"]))

    def test_named_unique_fit_is_review_or_confirmed_never_other(self):
        s = Scenario(noise=2)
        s.customer("A", "Quill Polymers Pvt Ltd", "QUILL POLYMERS")
        s.invoice("I1", "A", 123456.78, 20)
        s.bank_line("B1", 60, "NEFT CR QUILL POLYMERS", 123456.78)      # very late: below the match threshold
        ctx = run_ctx(s)
        r = investigate(ctx, "B1")
        self.assertIn(r["status"], ("review_recommendation", "confirmed_match"))
        if r["status"] == "review_recommendation":
            self.assertEqual(r["candidates"][0]["invoice_ids"], ["I1"])

    def test_matched_credit_is_confirmed(self):
        s = Scenario(noise=2)
        s.customer("A", "Quill Polymers Pvt Ltd", "QUILL POLYMERS")
        s.invoice("I1", "A", 98765.43, 20)
        s.bank_line("B1", 22, "NEFT CR QUILL POLYMERS KS/26-27/0301", 98765.43)
        ctx = run_ctx(s)
        self.assertTrue(any(g["bank_ids"] == ["B1"] for g in ctx.result["matches"]))
        self.assertEqual(investigate(ctx, "B1")["status"], "confirmed_match")

    def test_bounced_credit_is_unresolved_and_cites_the_reversal(self):
        s = Scenario(noise=2)
        s.customer("A", "Quill Polymers Pvt Ltd", "QUILL POLYMERS")
        s.invoice("I1", "A", 55555.55, 20)
        s.bank_line("B1", 22, "NEFT CR QUILL POLYMERS 642527311205", 55555.55)
        s.bank_line("R1", 24, "RETURN 642527311205 ACCOUNT CLOSED", -55555.55)
        r = investigate(run_ctx(s), "B1")
        self.assertEqual(r["status"], "unresolved")
        self.assertTrue(any("revers" in e or "returned" in e or "suspect" in e for e in r["evidence"]))

    def test_never_invents_ids(self):
        s = Scenario(noise=3)
        s.customer("A", "Quill Polymers Pvt Ltd", "QUILL POLYMERS")
        s.invoice("I1", "A", 44250.0, 20)
        s.invoice("I2", "A", 44250.0, 20)
        s.bank_line("B1", 22, "NEFT CR QUILL POLYMERS", 44250.0)
        s.email("m1.txt", 22, "We paid KS/26-27/9999 today, INR 44,250.\nQuill Polymers Pvt Ltd")
        ctx = run_ctx(s)
        for r in investigate_all(ctx).values():
            for c in r["candidates"]:
                self.assertTrue(set(c["invoice_ids"]) <= set(ctx.ledger.invoices))
                self.assertTrue(set(c["bank_ids"]) <= set(ctx.ledger.bank))

    def test_equal_invoices_same_customer_are_not_recommended(self):
        s = Scenario(noise=2)
        s.customer("A", "Quill Polymers Pvt Ltd", "QUILL POLYMERS")
        s.invoice("I1", "A", 44250.0, 20)
        s.invoice("I2", "A", 44250.0, 20)
        s.bank_line("B1", 22, "NEFT CR QUILL POLYMERS", 44250.0)
        r = investigate(run_ctx(s), "B1")
        self.assertEqual(r["status"], "unresolved")
        self.assertTrue(any("competing" in m or "separates" in m for m in r["missing"]))

    def test_investigation_does_not_change_the_result(self):
        s = Scenario(noise=4)
        s.customer("A", "Quill Polymers Pvt Ltd", "QUILL POLYMERS")
        s.invoice("I1", "A", 70800.0, 20)
        s.bank_line("B1", 22, "BY CLG 1", 70800.0)
        ctx = run_ctx(s)
        before = copy.deepcopy(ctx.result)
        investigate_all(ctx)
        self.assertEqual(before, ctx.result)

    def test_no_llm_calls_during_investigation(self):
        s = Scenario(noise=2)
        s.customer("A", "Quill Polymers Pvt Ltd", "QUILL POLYMERS")
        s.invoice("I1", "A", 70800.0, 20)
        s.bank_line("B1", 22, "BY CLG 1", 70800.0)
        ctx = run_ctx(s)
        calls = ctx.llm.calls
        investigate_all(ctx)
        self.assertEqual(ctx.llm.calls, calls)

    def test_unknown_txn_and_non_customer_lines(self):
        s = Scenario(noise=2)
        s.bank_line("X1", 10, "INT CREDIT SB", 120.0)
        ctx = run_ctx(s)
        self.assertEqual(investigate(ctx, "NOPE")["status"], "unresolved")
        self.assertEqual(investigate(ctx, "X1")["status"], "unresolved")
        self.assertNotIn("X1", {k for k, v in investigate_all(ctx).items() if v["status"] != "unresolved"})

    def test_remittance_email_is_found_as_evidence(self):
        s = Scenario(noise=2)
        s.customer("A", "Quill Polymers Pvt Ltd", "QUILL POLYMERS")
        s.invoice("I1", "A", 44250.0, 20)
        s.invoice("I2", "A", 44250.0, 20)
        s.bank_line("B1", 22, "NEFT CR QUILL POLYMERS 642527311299", 44250.0)
        s.email("m1.txt", 22, "Dear team,\nWe have paid KS/26-27/0302 today. UTR 642527311299.\nQuill Polymers Pvt Ltd")
        ctx = run_ctx(s)
        r = investigate(ctx, "B1")
        if r["status"] != "confirmed_match":
            self.assertTrue(any("m1.txt" in e for e in r["evidence"]))


if __name__ == "__main__":
    unittest.main()
