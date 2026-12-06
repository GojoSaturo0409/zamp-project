"""python -m finops reconcile <folder> --db finops.db [--tenant T]   |   python -m finops exceptions --db ..."""

import argparse
import json
import sys

from .app import Platform


def main(argv=None):
    ap = argparse.ArgumentParser(prog="finops")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reconcile")
    r.add_argument("folder")
    r.add_argument("--db", default="finops.db")
    r.add_argument("--tenant", default="default")
    e = sub.add_parser("exceptions")
    e.add_argument("--db", default="finops.db")
    e.add_argument("--tenant", default="default")
    e.add_argument("--limit", type=int, default=20)
    x = sub.add_parser("explain")
    x.add_argument("payment_id")
    x.add_argument("--db", default="finops.db")
    x.add_argument("--tenant", default="default")
    a = ap.parse_args(argv)
    p = Platform(a.db)
    if a.cmd == "reconcile":
        out = p.reconcile_folder(a.tenant, a.folder)
        out["invariant_violations"] = p.ledger.check_invariants(a.tenant)
        print(json.dumps(out, indent=1, default=str))
    elif a.cmd == "exceptions":
        for row in p.exceptions.queue(a.tenant, limit=a.limit):
            print(f"{row['priority']:6.2f} {row['kind']:22s} {row['subject']:30s} {row['summary'][:80]}")
    elif a.cmd == "explain":
        rows = p.store.q("SELECT d.* FROM decisions d JOIN allocations a ON a.decision_id=d.decision_id AND "
                         "a.tenant_id=d.tenant_id WHERE a.tenant_id=? AND a.payment_id=?", a.tenant, a.payment_id)
        for d in {r["decision_id"]: r for r in rows}.values():
            print(d["explanation"])
            print("policy:", d["policy"])
        if not rows:
            print("no committed allocation for", a.payment_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
