"""Three-part split payments (generate_named_splits): recovered when every part names the customer,
never when a part is anonymous or another customer's, or when two invoices make the split ambiguous."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scenario import Scenario  # noqa: E402


def world(desc3="NEFT CR ORCHID POLYMERS", decoy=False, gap=8):
    s = Scenario(noise=4, seed=11)
    s.customer("T1", "Orchid Polymers Pvt Ltd", "ORCHID POLYMERS")
    s.invoice("I001", "T1", 300000.00, 20)
    if decoy:
        s.invoice("I002", "T1", 300000.00, 21)
    s.bank_line("B001", 18, "NEFT CR ORCHID POLYMERS 1111", 100000.00)
    s.bank_line("B002", 18 + gap, "NEFT CR ORCHID POLYMERS 2222", 120000.00)
    s.bank_line("B003", 18 + 2 * gap, desc3, 80000.00)
    return s


G = (frozenset({"B001", "B002", "B003"}), frozenset({"I001"}))


class ThreePartSplit(unittest.TestCase):
    def test_all_parts_named_is_recovered(self):
        r = world().run()
        self.assertIn(G, r.matches | r.reviews)

    def test_anonymous_third_part_is_not_auto_matched(self):
        r = world(desc3="BY CLG 99887766").run()
        self.assertNotIn(G, r.matches)

    def test_other_customers_part_never_used(self):
        s = world(desc3="NEFT CR AMBER TILES PVT LTD")
        r = s.run()
        self.assertFalse(any("B003" in g[0] and "I001" in g[1] for g in r.matches))

    def test_parts_beyond_split_window_rejected(self):
        r = world(gap=20).run()
        self.assertNotIn(G, r.matches)

    def test_equal_decoy_invoice_blocks_auto_match(self):
        r = world(decoy=True).run()
        self.assertFalse(any(len(g[0]) == 3 for g in r.matches))

    def test_no_line_or_invoice_used_twice(self):
        r = world().run()
        bs = [b for g in r.matches | r.reviews for b in g[0]]
        iv = [i for g in r.matches | r.reviews for i in g[1]]
        self.assertEqual(len(bs), len(set(bs)))
        self.assertEqual(len(iv), len(set(iv)))


if __name__ == "__main__":
    unittest.main()
