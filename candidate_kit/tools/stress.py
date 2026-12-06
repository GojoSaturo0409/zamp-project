"""Run the engine on a synthetic hidden-scale dataset with a slow fake LLM; report score, time, memory.

    python tools/stress.py [--scale 19] [--seed 1] [--latency 2.0] [--solve path/to/solve.py]
"""

import argparse
import importlib.util
import json
import os
import resource
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.path.dirname(HERE)
sys.path.insert(0, KIT)
sys.path.insert(0, HERE)

from run import DEFAULT_PRICES, score  # noqa: E402
from synth import generate  # noqa: E402


SHEETS = {   # WORST_CASES EV-05: the three price sheets the assignment may use
    "lenient": {"wrong_match": -1000, "review": -50, "llm_inr_multiplier": 30},
    "default": {},
    "harsh": {"wrong_match": -5000, "review": -300, "llm_inr_multiplier": 300},
}


class SlowLLM:
    """Returns the generator's transcript of each scan after `latency` seconds; costs like Haiku."""

    def __init__(self, transcripts, latency):
        self.t, self.latency, self.spent_usd, self.calls = transcripts, latency, 0.0, 0
        self.lock = threading.Lock()

    def complete(self, prompt, model=None, max_tokens=512, system=None, json_mode=False, temperature=0.0, images=None):
        time.sleep(self.latency)
        with self.lock:
            self.calls += 1
            self.spent_usd += 0.00018
        return self.t.get(os.path.basename(images[0]), "") if images else ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scale", type=int, default=19)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--latency", type=float, default=2.0)
    ap.add_argument("--solve", default=os.path.join(KIT, "solve.py"))
    ap.add_argument("--sheet", choices=sorted(SHEETS), default="default")
    a = ap.parse_args()
    out = tempfile.mkdtemp(prefix="kestrel_synth_")
    stats = generate(out, a.scale, a.seed)
    spec = importlib.util.spec_from_file_location("cand", a.solve)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, os.path.dirname(os.path.abspath(a.solve)))
    spec.loader.exec_module(mod)
    llm = SlowLLM(json.load(open(os.path.join(out, "scan_transcripts.json"))), a.latency)
    t0 = time.time()
    prices = {**DEFAULT_PRICES, **SHEETS[a.sheet]}
    res = mod.solve(out, dict(prices), llm)
    elapsed = time.time() - t0
    s, tags, _ = score(res, json.load(open(os.path.join(out, "answers.json"))), prices, llm.spent_usd)
    peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(json.dumps({"sheet": a.sheet, "llm_usd": round(llm.spent_usd, 4), "data": stats, "elapsed_s": round(elapsed, 1), "peak_rss_mb": round(peak_mb),
                      "llm_calls": llm.calls, **s}))
    for t, (c, n, r) in sorted(tags.items()):
        print(f"  {t:12s} {c:4d} / {n:4d}  ({r})")


if __name__ == "__main__":
    main()
