"""Collect (features, p, label) for every scored candidate, for the calibration study.

    python tools/calib_collect.py --synth 101 130 --scale 20 --gen 1000 1219 --out results/calibration

Populations are written to separate files and never mixed:
  synth_<seed>.jsonl  synthetic stress worlds (tools/synth.py)      -> fitting / grouped cross-validation
  gen.jsonl           generated adversarial worlds (tests/advgen.py) -> cross-check
  dev.jsonl           development data -> REPORTED ONLY (its answer key was inspected during development)
Label = the candidate group is exactly a true group. `emitted` = what the engine did with it.
"""

import argparse
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.path.dirname(HERE)
sys.path[:0] = [KIT, HERE, os.path.join(KIT, "tests")]

from recon.pipeline import build_and_run  # noqa: E402


def rows_for(ctx, truth: set, population: str, group: str):
    kind = {}
    for k in ("matches", "needs_review"):
        for g in ctx.result[k]:
            kind[(frozenset(g["bank_ids"]), frozenset(g["invoice_ids"]))] = k
    out = []
    for c in ctx.candidates:
        key = (frozenset(c.bank_ids), frozenset(c.invoice_ids))
        out.append({"population": population, "group": group, "customer": c.customer_id or "",
                    "bank": list(c.bank_ids), "inv": list(c.invoice_ids),
                    "label": int(key in truth), "p": round(c.p or 0.0, 6), "p_model": round(c.p_model, 6),
                    "logit": round(c.logit, 4), "rivals": c.rivals, "emitted": kind.get(key, "none"),
                    "suspect_cap": (c.p or 0) < c.p_model - 1e-9, **c.features})
    return out


def synth(seed, scale):
    from stress import SlowLLM
    from synth import generate
    d = tempfile.mkdtemp(prefix="calib_")
    generate(d, scale, seed)
    llm = SlowLLM(json.load(open(os.path.join(d, "scan_transcripts.json"))), 0.0)
    ctx = build_and_run(d, {}, llm)
    truth = {(frozenset(g["bank_ids"]), frozenset(g["invoice_ids"])) for g in json.load(open(os.path.join(d, "answers.json")))["groups"]}
    return rows_for(ctx, truth, "synthetic", f"synth{seed}")


def gen(seed):
    from advgen import build
    from test_generated_adversarial import k_for
    w = build(seed, k_for(seed))
    d = tempfile.mkdtemp(prefix="calibg_")
    w.s.write(d)
    ctx = build_and_run(d, {}, None)
    return rows_for(ctx, set(w.allowed), "generated", f"gen{seed}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--synth", type=int, nargs=2, default=[101, 130])
    ap.add_argument("--scale", type=int, default=20)
    ap.add_argument("--gen", type=int, nargs=2, default=[1000, 1219])
    ap.add_argument("--out", default=os.path.join(KIT, "results", "calibration"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    for seed in range(a.synth[0], a.synth[1] + 1):
        with open(os.path.join(a.out, f"synth_{seed}.jsonl"), "w") as f:
            for r in synth(seed, a.scale):
                f.write(json.dumps(r) + "\n")
        print("synth", seed, flush=True)
    with open(os.path.join(a.out, "gen.jsonl"), "w") as f:
        for seed in range(a.gen[0], a.gen[1] + 1):
            for r in gen(seed):
                f.write(json.dumps(r) + "\n")
    ctx = build_and_run(os.path.join(KIT, "data"), {}, None)
    truth = {(frozenset(g["bank_ids"]), frozenset(g["invoice_ids"]))
             for g in json.load(open(os.path.join(KIT, "answers_dev.json")))["groups"]}
    with open(os.path.join(a.out, "dev.jsonl"), "w") as f:
        for r in rows_for(ctx, truth, "dev_contaminated", "dev"):
            f.write(json.dumps(r) + "\n")
    print("done")


if __name__ == "__main__":
    main()
