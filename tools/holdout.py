"""Sealed holdout. Run ONCE, after the code is frozen; never used for tuning.

    python tools/holdout.py --freeze-file results/freeze/FREEZE.json [--run 2]

1. Verifies the sha256 of recon/ and finops/ against the freeze record (refuses to run if the code changed).
2. Generated worlds on never-run seeds: precision violations, recall, undecidable count.
3. Synthetic hidden-scale dataset on a never-run seed, scale 40, under each price sheet.
Run 1 (first freeze): generated 50000-50299, synthetic seed 9. Run 2 (after the completion pass): 60000-60299, seed 11.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.path.dirname(HERE)
sys.path[:0] = [KIT, HERE, os.path.join(KIT, "tests")]


def tree_hash(root):
    h = hashlib.sha256()
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d != "__pycache__")
        for fn in sorted(fns):
            if fn.endswith(".py"):
                p = os.path.join(dp, fn)
                h.update(os.path.relpath(p, KIT).encode())
                h.update(open(p, "rb").read())
    return h.hexdigest()


def freeze(path):
    rec = {"recon": tree_hash(os.path.join(KIT, "recon")), "finops": tree_hash(os.path.join(KIT, "finops")),
           "solve.py": hashlib.sha256(open(os.path.join(KIT, "solve.py"), "rb").read()).hexdigest(),
           "frozen_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    json.dump(rec, open(path, "w"), indent=1)
    return rec


def generated(seeds):
    from advgen import build, violations
    from test_generated_adversarial import k_for
    bad, multi, und, tg, tm, matched_undecidable = [], 0, 0, 0, 0, 0
    for seed in seeds:
        w = build(seed, k_for(seed))
        multi += len(w.conditions) >= 5
        und += not w.decidable
        r = w.s.run()
        v = violations(w, r)
        if v:
            bad.append((w.name, v))
        target = [g for g in w.allowed if any(i.startswith("I") and not i.startswith("IN") for i in g[1])]
        tg += len(target)
        tm += sum(g in r.matches for g in target)
    return {"worlds": len(seeds), "multi_condition": multi, "undecidable": und, "violations": len(bad),
            "violation_detail": bad, "target_recall": f"{tm}/{tg}"}


def synthetic(seed, scale, sheet):
    from run import DEFAULT_PRICES, score
    from stress import SHEETS, SlowLLM
    from synth import generate
    out = tempfile.mkdtemp(prefix="kestrel_holdout_")
    stats = generate(out, scale, seed)
    spec = importlib.util.spec_from_file_location("cand", os.path.join(KIT, "solve.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    llm = SlowLLM(json.load(open(os.path.join(out, "scan_transcripts.json"))), 2.0)
    prices = {**DEFAULT_PRICES, **SHEETS[sheet]}
    t0 = time.time()
    res = mod.solve(out, dict(prices), llm)
    el = time.time() - t0
    s, _, _ = score(res, json.load(open(os.path.join(out, "answers.json"))), prices, llm.spent_usd)
    return {"sheet": sheet, "data": stats, "elapsed_s": round(el, 1), "llm_calls": llm.calls,
            "llm_usd": round(llm.spent_usd, 4), **{k: s[k] for k in ("correct", "wrong", "review_right",
                                                                      "review_wrong", "score_inr", "score_pct")}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--freeze-file", required=True)
    ap.add_argument("--freeze", action="store_true", help="record the hashes (do this once, before running)")
    ap.add_argument("--run", type=int, default=1, choices=(1, 2))
    a = ap.parse_args()
    if a.freeze:
        print(json.dumps(freeze(a.freeze_file), indent=1))
        return
    rec = json.load(open(a.freeze_file))
    now = {"recon": tree_hash(os.path.join(KIT, "recon")), "finops": tree_hash(os.path.join(KIT, "finops"))}
    if any(rec[k] != now[k] for k in now):
        sys.exit(f"code changed since freeze: {rec} vs {now}")
    seeds, synth_seed = {1: (range(50000, 50300), 9), 2: (range(60000, 60300), 11)}[a.run]
    out = {"freeze": rec, "run": a.run, "generated": generated(seeds)}
    out["synthetic"] = [synthetic(synth_seed, 40, sh) for sh in ("default", "lenient", "harsh")]
    print(json.dumps(out, indent=1, default=str))


if __name__ == "__main__":
    main()
