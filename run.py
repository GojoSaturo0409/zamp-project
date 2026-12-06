"""Local scorer.

    python run.py                        # score solve.py on the dev set, default prices
    python run.py --solve path/solve.py --misses
    python run.py --prices my_prices.json

solve.py must define:  solve(data_dir: str, prices: dict, llm: LLM) -> dict
returning {"matches": [{"bank_ids": [...], "invoice_ids": [...]}, ...],
           "needs_review": [same shape]}
"""

import argparse
import importlib.util
import json
import os
import sys
import threading
import time
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from llm import LLM  # noqa: E402

USD_INR = 85.0
TIME_LIMIT_S = 300
DEFAULT_PRICES = {"correct_match": 500, "wrong_match": -2000, "review": -100,
                  "review_was_right_bonus": 300, "llm_inr_multiplier": 100}


def load_solve(path):
    spec = importlib.util.spec_from_file_location("candidate_solve", path)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, os.path.dirname(os.path.abspath(path)))
    spec.loader.exec_module(mod)
    return mod.solve


def key(g):
    return (frozenset(g["bank_ids"]), frozenset(g["invoice_ids"]))


def score(result, answers, prices, spent_usd):
    truth = {key(g): g["tags"] for g in answers["groups"]}
    seen_b, seen_i = set(), set()
    out = {"correct": 0, "wrong": 0, "review_right": 0, "review_wrong": 0, "invalid": 0}
    tag_stats = defaultdict(lambda: [0, 0, 0])  # matched-correct, total, reviewed-right
    misses = []
    got = {}
    for kind in ("matches", "needs_review"):
        for g in result.get(kind, []):
            b, i = list(map(str, g.get("bank_ids", []))), list(map(str, g.get("invoice_ids", [])))
            if not b or (seen_b & set(b)) or (seen_i & set(i)):
                out["invalid"] += 1
                continue
            seen_b |= set(b)
            seen_i |= set(i)
            k = (frozenset(b), frozenset(i))
            ok = k in truth
            got[k] = kind
            if kind == "matches":
                out["correct" if ok else "wrong"] += 1
                if not ok:
                    misses.append(("WRONG", sorted(b), sorted(i)))
            else:
                out["review_right" if ok else "review_wrong"] += 1
    for k, tags in truth.items():
        for t in tags:
            tag_stats[t][1] += 1
            if got.get(k) == "matches":
                tag_stats[t][0] += 1
            elif got.get(k) == "needs_review":
                tag_stats[t][2] += 1
        if k not in got:
            misses.append(("MISSED", sorted(k[0]), sorted(k[1]), tags))
    p = prices
    llm_cost = spent_usd * USD_INR * p["llm_inr_multiplier"]
    total = (out["correct"] * p["correct_match"] + (out["wrong"] + out["invalid"]) * p["wrong_match"]
             + (out["review_right"] + out["review_wrong"]) * p["review"]
             + out["review_right"] * p["review_was_right_bonus"] - llm_cost)
    best = len(truth) * p["correct_match"]
    return {**out, "llm_cost_inr": round(llm_cost), "score_inr": round(total), "max_inr": best,
            "score_pct": round(100 * total / best, 1)}, tag_stats, misses


def run_solve(solve, data_dir, prices, llm):
    box = {}

    def target():
        try:
            box["result"] = solve(data_dir, prices, llm)
        except Exception as e:  # report candidate crashes instead of dying
            box["error"] = repr(e)

    t = threading.Thread(target=target, daemon=True)
    t0 = time.time()
    t.start()
    t.join(TIME_LIMIT_S)
    elapsed = time.time() - t0
    if t.is_alive():
        return {"matches": [], "needs_review": []}, elapsed, f"TIMEOUT after {TIME_LIMIT_S}s"
    return box.get("result") or {"matches": [], "needs_review": []}, elapsed, box.get("error")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--solve", default=os.path.join(HERE, "solve.py"))
    ap.add_argument("--data", default=os.path.join(HERE, "data"))
    ap.add_argument("--answers", default=os.path.join(HERE, "answers_dev.json"))
    ap.add_argument("--prices", default=None)
    ap.add_argument("--misses", action="store_true")
    ap.add_argument("--json", action="store_true", help="print one JSON line only")
    ap.add_argument("--no-cache", action="store_true", help="ignore .llm_cache.jsonl (always pay)")
    a = ap.parse_args()
    prices = dict(DEFAULT_PRICES)
    if a.prices:
        prices.update(json.load(open(a.prices)))
    llm = LLM(cache_path=None if a.no_cache else os.path.join(HERE, ".llm_cache.jsonl"))
    answers = json.load(open(a.answers))
    result, elapsed, err = run_solve(load_solve(a.solve), a.data, prices, llm)
    s, tags, misses = score(result, answers, prices, llm.spent_usd)
    s.update(elapsed_s=round(elapsed, 1), error=err, **llm.summary())
    if a.json:
        print(json.dumps(s))
        return
    print(json.dumps(s, indent=1))
    print("\nper tag: matched-correct / total  (reviewed-correct)")
    for t, (c, n, r) in sorted(tags.items()):
        print(f"  {t:16s} {c:3d} / {n:3d}  ({r})")
    if a.misses:
        print("\nmisses:")
        for m in misses:
            print("  ", *m)


if __name__ == "__main__":
    main()
