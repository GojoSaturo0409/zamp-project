"""220 generated adversarial worlds (>= 60 with five or more interacting conditions) + the precision property.

Two disjoint seed ranges: the DEV range may be inspected and debugged; the HOLDOUT range is run only by
tools/holdout.py after a code freeze and is not part of this test module.
"""

import os
import sys
import unittest
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from advgen import build, violations  # noqa: E402

DEV_SEEDS = range(1000, 1220)
CATALOGUE_SEEDS = range(3000, 3100)      # WORST_CASES.md behaviours forced in (3 extras on a 2-condition base)


def k_for(seed):
    return [1, 2, 3, 4, 5, 6, 7][seed % 7] if seed % 7 else 5


class GeneratedAdversarial(unittest.TestCase):
    def test_precision_property_over_generated_worlds(self):
        bad, multi, recall = [], 0, Counter()
        worlds = [(sd, k_for(sd), None) for sd in DEV_SEEDS] + [(sd, 2, 3) for sd in CATALOGUE_SEEDS]
        for seed, k, extras in worlds:
            w = build(seed, k, extras)
            recall["undecidable"] += not w.decidable
            multi += len(w.conditions) >= 5
            r = w.s.run()
            v = violations(w, r)
            if v:
                bad.append((w.name, v))
            target = [g for g in w.allowed if any(i.startswith("I") and not i.startswith("IN") for i in g[1])]
            recall["target_groups"] += len(target)
            recall["target_matched"] += sum(g in r.matches for g in target)
        self.assertGreaterEqual(multi, 50)
        # a precision-only check passes an engine that matches nothing (seen once: a crash made solve() return
        # empty and this test still passed). Recall must stay near its measured level (142/237 over the first 220 at writing).
        self.assertGreaterEqual(recall["target_matched"], 0.55 * recall["target_groups"],
                                "recall collapsed: the engine is probably failing, not being careful")
        print(f"\n    generated worlds: {len(worlds)}, multi-condition (>=5): {multi}, "
              f"undecidable (truth not knowable, must not be matched): {recall['undecidable']}, "
              f"target recall {recall['target_matched']}/{recall['target_groups']}")
        self.assertEqual(bad, [], "\n".join(f"{n}: {v}" for n, v in bad))


if __name__ == "__main__":
    unittest.main()
