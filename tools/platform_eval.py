"""Score the platform's *committed allocations* (not solve() output) against an answers file.

    python tools/platform_eval.py <data_dir> <answers.json> [--db path]

Reports exact-group precision/recall of autonomous commits, wrong money moved, exception counts by kind,
and invariant violations. A committed group counts as right only if it equals a true group exactly.
"""

import argparse
import json
import os
import sys
import tempfile
import time

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, KIT)

from finops.app import Platform  # noqa: E402


def evaluate(data_dir, answers_path, db=None, llm=None, prices=None, tenant="eval"):
    db = db or os.path.join(tempfile.mkdtemp(), "eval.db")
    p = Platform(db)
    t0 = time.time()
    run = p.reconcile_folder(tenant, data_dir, prices, llm)
    elapsed = time.time() - t0
    truth = {(frozenset(g["bank_ids"]), frozenset(g["invoice_ids"])) for g in json.load(open(answers_path))["groups"]}
    groups = {}
    for r in p.store.q("SELECT decision_id, payment_id, invoice_id, pay_minor FROM allocations WHERE tenant_id=? AND actor='system:reconciler'", tenant):
        g = groups.setdefault(r["decision_id"], [set(), set(), 0])
        g[0].add(r["payment_id"]); g[1].add(r["invoice_id"]); g[2] += r["pay_minor"]
    right = [g for g in groups.values() if (frozenset(g[0]), frozenset(g[1])) in truth]
    wrong = [g for g in groups.values() if (frozenset(g[0]), frozenset(g[1])) not in truth]
    kinds = {}
    for r in p.store.q("SELECT kind FROM exceptions WHERE tenant_id=?", tenant):
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    return {"committed_groups": len(groups), "exact_right": len(right), "wrong": len(wrong),
            "precision": round(len(right) / len(groups), 4) if groups else None,
            "recall": round(len(right) / len(truth), 4), "wrong_money_minor": sum(g[2] for g in wrong),
            "wrong_groups": [[sorted(g[0]), sorted(g[1])] for g in wrong][:20],
            "exceptions": kinds, "invariant_violations": p.ledger.check_invariants(tenant),
            "audit_chain_ok": p.store.verify_audit_chain()[0], "elapsed_s": round(elapsed, 2), "status": run["status"]}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir")
    ap.add_argument("answers")
    ap.add_argument("--db")
    a = ap.parse_args()
    print(json.dumps(evaluate(a.data_dir, a.answers, a.db), indent=1))
