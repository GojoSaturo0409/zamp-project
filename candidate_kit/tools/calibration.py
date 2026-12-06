"""Reliability table: does a predicted p of 0.9 mean 90% of such groups are exactly right?

    python tools/calibration.py [--synth-seeds 1 2] [--scale 40]

Uses dev (answers_dev.json) plus synthetic worlds. For every emitted group (match or review) it
records the engine's p and whether the group is exactly right, then buckets by p.
"""

import argparse
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.path.dirname(HERE)
sys.path.insert(0, KIT)
sys.path.insert(0, HERE)

from recon.pipeline import build_and_run  # noqa: E402
from stress import SlowLLM  # noqa: E402
from synth import generate  # noqa: E402

BUCKETS = [0.0, 0.33, 0.5, 0.7, 0.8, 0.864, 0.9, 0.95, 0.99, 1.01]


def collect(data_dir, answers_path, llm):
    truth = {(frozenset(g["bank_ids"]), frozenset(g["invoice_ids"])) for g in json.load(open(answers_path))["groups"]}
    ctx = build_and_run(data_dir, {}, llm)
    emitted = {(frozenset(g["bank_ids"]), frozenset(g["invoice_ids"]))
               for k in ("matches", "needs_review") for g in ctx.result[k]}
    return [(c.p, c.key in truth) for c in ctx.candidates if c.key in emitted]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--synth-seeds", type=int, nargs="*", default=[1, 2])
    ap.add_argument("--scale", type=int, default=40)
    a = ap.parse_args()
    rows = collect(os.path.join(KIT, "data"), os.path.join(KIT, "answers_dev.json"), None)
    for seed in a.synth_seeds:
        out = tempfile.mkdtemp()
        generate(out, a.scale, seed)
        llm = SlowLLM(json.load(open(os.path.join(out, "scan_transcripts.json"))), 0.0)
        rows += collect(out, os.path.join(out, "answers.json"), llm)
    print(f"{'p bucket':>14} {'n':>6} {'mean p':>7} {'right':>7}")
    for lo, hi in zip(BUCKETS, BUCKETS[1:]):
        b = [(p, ok) for p, ok in rows if lo <= p < hi]
        if b:
            print(f"[{lo:.3f},{hi:.3f}) {len(b):6d} {sum(p for p, _ in b) / len(b):7.3f} {sum(ok for _, ok in b) / len(b):7.3f}")


if __name__ == "__main__":
    main()
