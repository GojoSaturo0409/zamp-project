"""Calibration study (offline analysis; uses numpy / scikit-learn / matplotlib, which the engine never imports).

    python tools/calibration_study.py [--in results/calibration] [--out results/calibration_study]

* Decision population: candidates with p >= 0.15 (below that no sheet ever matches or reviews).
* Validation: GroupKFold over synthetic SEEDS (a seed is an independent world: its own customers and period),
  so no customer or period is in both the fitting and the evaluation fold.
* Cross-population check: fitted on all synthetic seeds, evaluated on generated worlds and on dev. Dev is
  reported only and labelled contaminated (its answer key was inspected during development).
* Methods: raw p (baseline), Platt on logit(p), isotonic on p, L2 logistic regression on structured features,
  evidence-tier table (Beta(1,1) posterior per tier), and a conservative lower bound (Wilson 90% per isotonic
  block). Reported: Brier, log loss, ECE (10 equal-width bins), reliability diagrams, and calibration by
  evidence category, allocation shape and confidence band.
"""

import argparse
import glob
import json
import math
import os

import numpy as np
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EPS = 1e-4
CATS = {"identity": ["none", "truncated", "full", "ambiguous", "conflict", "group_payer"],
        "bank_ref": ["none", "exact", "partial", "conflict"],
        "claim_link": ["none", "amount", "utr"],
        "claim_ref": ["none", "exact", "partial", "other"],
        "fit": ["exact", "fee", "fx", "gateway", "declared"]}
BOOLS = ["contradicted", "specific_amount", "documented", "group_payer", "unknown_payer", "named_stranger",
         "gateway", "fx", "retry", "suspect_cap"]
NUMS = ["claim_best", "claim_worst", "n_docs", "n_independent_sources", "date_score", "n_lines", "n_invoices",
        "extra_invoices", "rivals"]


def load(path_glob):
    rows = []
    for p in sorted(glob.glob(path_glob)):
        with open(p) as f:
            rows += [json.loads(x) for x in f if x.strip()]
    return [r for r in rows if r["p"] >= 0.15]


def logit(p):
    p = np.clip(p, EPS, 1 - EPS)
    return np.log(p / (1 - p))


def featurize(rows):
    X = []
    for r in rows:
        v = []
        for k, vals in CATS.items():
            v += [1.0 if r.get(k) == x else 0.0 for x in vals[1:]]
        v += [1.0 if r.get(k) else 0.0 for k in BOOLS]
        v += [float(r.get(k) or 0) for k in NUMS]
        v.append(float(logit(np.array([r["p"]]))[0]))
        X.append(v)
    return np.array(X)


def metrics(y, p, bins=10):
    p = np.clip(p, EPS, 1 - EPS)
    brier = float(np.mean((p - y) ** 2))
    ll = float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))
    edges = np.linspace(0, 1, bins + 1)
    ece, table = 0.0, []
    for lo, hi in zip(edges, edges[1:]):
        m = (p >= lo) & (p < hi if hi < 1 else p <= hi)
        if m.sum():
            gap = abs(p[m].mean() - y[m].mean())
            ece += m.mean() * gap
            table.append([round(lo, 2), round(hi, 2), int(m.sum()), round(float(p[m].mean()), 4),
                          round(float(y[m].mean()), 4)])
    return {"n": int(len(y)), "brier": round(brier, 5), "log_loss": round(ll, 5), "ece": round(float(ece), 5),
            "bins": table}


def wilson_lower(k, n, z=1.2816):          # one-sided 90 %
    if n == 0:
        return 0.0
    ph = k / n
    d = 1 + z * z / n
    c = ph + z * z / (2 * n)
    a = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n))
    return (c - a) / d


class Iso:
    def fit(self, p, y):
        self.m = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0).fit(p, y)
        # blocks for the lower bound
        xs = np.sort(np.unique(self.m.X_thresholds_))
        self.blocks = []
        vals = self.m.y_thresholds_
        xt = self.m.X_thresholds_
        start = 0
        for i in range(1, len(vals) + 1):
            if i == len(vals) or vals[i] != vals[start]:
                lo, hi = xt[start], xt[i - 1]
                m = (p >= lo) & (p <= hi)
                self.blocks.append((lo, hi, int(y[m].sum()), int(m.sum())))
                start = i
        del xs
        return self

    def predict(self, p):
        return self.m.predict(p)

    def lower(self, p):
        out = np.zeros(len(p))
        for j, x in enumerate(p):
            blk = [b for b in self.blocks if b[0] <= x <= b[1]] or [min(self.blocks, key=lambda b: min(abs(x - b[0]), abs(x - b[1])))]
            lo, hi, k, n = blk[0]
            out[j] = wilson_lower(k, n)
        # keep it monotone: running maximum over sorted p
        order = np.argsort(p)
        run = 0.0
        for j in order:
            run = max(run, out[j])
            out[j] = run
        return out


def tier(r):
    """Evidence tiers: what kind of proof names *these* invoices, and from how many independent sources."""
    doc = r["bank_ref"] == "exact" or (r["claim_ref"] == "exact" and r["claim_link"] != "none")
    name = r["identity"] in ("full", "truncated", "group_payer")
    if r["contradicted"] or r["identity"] == "conflict" or r["bank_ref"] == "conflict" or r["suspect_cap"]:
        return "T0_contradicted"
    if doc and name:
        return "T1_document+name"
    if doc:
        return "T2_document_only"
    if name and r["fit"] in ("exact", "fx") and r["rivals"] == 0:
        return "T3_name+exact_amount_unique"
    if name:
        return "T4_name+amount"
    return "T5_amount_only"


class Tier:
    def fit(self, rows, y):
        self.t = {}
        for r, v in zip(rows, y):
            k = tier(r)
            a, b = self.t.get(k, (1, 1))
            self.t[k] = (a + v, b + 1 - v)
        return self

    def predict(self, rows):
        return np.array([self.t.get(tier(r), (1, 1))[0] / sum(self.t.get(tier(r), (1, 1))) for r in rows])


def fit_predict(method, tr_rows, te_rows):
    ytr = np.array([r["label"] for r in tr_rows], float)
    ptr = np.array([r["p"] for r in tr_rows])
    pte = np.array([r["p"] for r in te_rows])
    if method == "raw":
        return pte
    if method == "platt":
        m = LogisticRegression(C=1e6, max_iter=1000).fit(logit(ptr).reshape(-1, 1), ytr)
        return m.predict_proba(logit(pte).reshape(-1, 1))[:, 1]
    if method == "isotonic":
        return Iso().fit(ptr, ytr).predict(pte)
    if method == "isotonic_lower90":
        return Iso().fit(ptr, ytr).lower(pte)
    if method == "logreg_l2":
        Xtr, Xte = featurize(tr_rows), featurize(te_rows)
        mu, sd = Xtr.mean(0), Xtr.std(0) + 1e-9
        m = LogisticRegression(C=0.3, max_iter=4000).fit((Xtr - mu) / sd, ytr)
        return m.predict_proba((Xte - mu) / sd)[:, 1]
    if method == "tier":
        return Tier().fit(tr_rows, ytr).predict(te_rows)
    raise ValueError(method)


METHODS = ["raw", "platt", "isotonic", "isotonic_lower90", "logreg_l2", "tier"]


def by(rows, y, p, key):
    out = {}
    for r, yy, pp in zip(rows, y, p):
        k = key(r)
        out.setdefault(k, [[], []])
        out[k][0].append(yy)
        out[k][1].append(pp)
    return {k: {"n": len(v[0]), "mean_p": round(float(np.mean(v[1])), 4), "observed": round(float(np.mean(v[0])), 4)}
            for k, v in sorted(out.items())}


def shape(r):
    return f'{"1" if r["n_lines"] == 1 else ("2" if r["n_lines"] == 2 else "3+")}L:{"1" if r["n_invoices"] == 1 else ("2-4" if r["n_invoices"] <= 4 else "5+")}I'


def band(p):
    return "≥0.95" if p >= 0.95 else "0.86-0.95" if p >= 0.86 else "0.5-0.86" if p >= 0.5 else "<0.5"


def reliability_plot(curves, path, title):
    plt.figure(figsize=(5.2, 5.2))
    plt.plot([0, 1], [0, 1], "--", color="#888", lw=1)
    for name, (y, p) in curves.items():
        m = metrics(y, p)
        xs = [b[3] for b in m["bins"]]
        ys = [b[4] for b in m["bins"]]
        plt.plot(xs, ys, "o-", ms=4, label=f'{name} (ECE {m["ece"]:.3f})')
    plt.xlabel("predicted probability")
    plt.ylabel("observed frequency (group exactly right)")
    plt.title(title, fontsize=10)
    plt.legend(fontsize=7, loc="upper left")
    plt.xlim(0, 1)
    plt.ylim(0, 1.02)
    plt.tight_layout()
    plt.savefig(path, dpi=130)
    plt.close()


def main():
    import argparse as _a
    ap = _a.ArgumentParser()
    ap.add_argument("--in", dest="inp", default=os.path.join(KIT, "results", "calibration"))
    ap.add_argument("--out", default=os.path.join(KIT, "results", "calibration_study"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    syn = load(os.path.join(a.inp, "synth_*.jsonl"))
    gen = load(os.path.join(a.inp, "gen.jsonl"))
    dev = load(os.path.join(a.inp, "dev.jsonl"))
    groups = np.array([r["group"] for r in syn])
    y = np.array([r["label"] for r in syn], float)
    report = {"population_sizes": {"synthetic": len(syn), "generated": len(gen), "dev_contaminated": len(dev)},
              "positive_rate": {"synthetic": round(float(y.mean()), 4)}}

    # ---- grouped cross-validation on synthetic seeds
    gkf = GroupKFold(n_splits=5)
    oof = {m: np.zeros(len(syn)) for m in METHODS}
    for tr, te in gkf.split(np.zeros(len(syn)), y, groups):
        trr, ter = [syn[i] for i in tr], [syn[i] for i in te]
        for m in METHODS:
            oof[m][te] = fit_predict(m, trr, ter)
    report["grouped_cv_synthetic"] = {m: {k: v for k, v in metrics(y, oof[m]).items() if k != "bins"} for m in METHODS}
    report["reliability_bins_raw_synthetic"] = metrics(y, oof["raw"])["bins"]
    report["reliability_bins_isotonic_synthetic"] = metrics(y, oof["isotonic"])["bins"]

    # ---- cross-population: fit on all synthetic, evaluate generated and dev
    for name, pop in (("generated", gen), ("dev_contaminated", dev)):
        yy = np.array([r["label"] for r in pop], float)
        report[f"transfer_to_{name}"] = {m: {k: v for k, v in metrics(yy, fit_predict(m, syn, pop)).items() if k != "bins"}
                                         for m in METHODS}

    # ---- breakdowns of the RAW engine probability (what the engine uses today) and of isotonic
    for m in ("raw", "isotonic"):
        report[f"by_tier_{m}"] = by(syn, y, oof[m], tier)
        report[f"by_shape_{m}"] = by(syn, y, oof[m], shape)
        report[f"by_band_{m}"] = by(syn, y, oof[m], lambda r: band(r["p"]))
        report[f"by_fit_{m}"] = by(syn, y, oof[m], lambda r: r["fit"])
        report[f"by_provenance_{m}"] = by(syn, y, oof[m], lambda r: r["provenance"])

    # ---- non-monotonicity of the raw probability: fine bins
    fine = np.linspace(0.15, 1.0, 18)
    mono = []
    praw = np.array([r["p"] for r in syn])
    for lo, hi in zip(fine, fine[1:]):
        msk = (praw >= lo) & (praw < hi if hi < 1 else praw <= hi)
        if msk.sum():
            mono.append([round(lo, 3), round(hi, 3), int(msk.sum()), round(float(y[msk].mean()), 4)])
    report["raw_fine_bins"] = mono
    viol = [(a_, b_) for a_, b_ in zip(mono, mono[1:]) if b_[3] < a_[3] - 0.02 and min(a_[2], b_[2]) >= 30]
    report["raw_non_monotone_steps"] = viol
    # what is in the bins that break monotonicity
    expl = {}
    for a_, b_ in viol:
        msk = (praw >= b_[0]) & (praw < b_[1])
        wrong = [r for r, yy in zip(syn, y) if yy == 0 and b_[0] <= r["p"] < b_[1]]
        expl[f"{b_[0]}-{b_[1]}"] = {"n": int(msk.sum()), "wrong": len(wrong),
                                    "wrong_by_tier": by(wrong, [0] * len(wrong), [0] * len(wrong), tier),
                                    "wrong_by_fit": {k: v["n"] for k, v in by(wrong, [0] * len(wrong), [0] * len(wrong), lambda r: r["fit"]).items()},
                                    "wrong_by_rivals": {k: v["n"] for k, v in by(wrong, [0] * len(wrong), [0] * len(wrong), lambda r: min(r["rivals"], 3)).items()}}
    report["non_monotone_explanation"] = expl

    # ---- correlated evidence: is "name + document" over-confident versus name alone / document alone?
    corr = {}
    for k, msk in {"name_only": lambda r: r["identity"] in ("full", "truncated") and r["bank_ref"] == "none" and r["claim_ref"] == "none",
                   "doc_only": lambda r: r["identity"] not in ("full", "truncated") and (r["bank_ref"] == "exact" or r["claim_ref"] == "exact"),
                   "name+doc_one_source": lambda r: r["identity"] in ("full", "truncated") and (r["bank_ref"] == "exact" or r["claim_ref"] == "exact") and r["n_independent_sources"] <= 1,
                   "name+doc_two_sources": lambda r: r["identity"] in ("full", "truncated") and (r["bank_ref"] == "exact" or r["claim_ref"] == "exact") and r["n_independent_sources"] >= 2}.items():
        sel = [(r, yy) for r, yy in zip(syn, y) if msk(r)]
        if sel:
            corr[k] = {"n": len(sel), "mean_raw_p": round(float(np.mean([r["p"] for r, _ in sel])), 4),
                       "mean_logit": round(float(np.mean([r["logit"] for r, _ in sel])), 3),
                       "observed": round(float(np.mean([yy for _, yy in sel])), 4)}
    report["correlated_evidence"] = corr

    # ---- logistic regression coefficients (interpretation only)
    X = featurize(syn)
    mu, sd = X.mean(0), X.std(0) + 1e-9
    lr = LogisticRegression(C=0.3, max_iter=4000).fit((X - mu) / sd, y)
    names = [f"{k}={v}" for k, vals in CATS.items() for v in vals[1:]] + BOOLS + NUMS + ["logit(p)"]
    report["logreg_standardised_coefficients"] = sorted(((n, round(float(c), 3)) for n, c in zip(names, lr.coef_[0])),
                                                        key=lambda t: -abs(t[1]))

    # ---- shipped map: isotonic fitted on ALL synthetic seeds, plus its 90 % lower bound
    iso = Iso().fit(np.array([r["p"] for r in syn]), y)
    grid = [round(x, 3) for x in np.linspace(0.15, 1.0, 86)]
    report["shipped_map"] = {"x": grid, "isotonic": [round(float(v), 4) for v in iso.predict(np.array(grid))],
                             "lower90": [round(float(v), 4) for v in iso.lower(np.array(grid))]}

    # ---- plots
    reliability_plot({m: (y, oof[m]) for m in ("raw", "platt", "isotonic", "logreg_l2", "tier")},
                     os.path.join(a.out, "reliability_synthetic_cv.png"), "Synthetic (5-fold grouped by seed)")
    yg = np.array([r["label"] for r in gen], float)
    reliability_plot({m: (yg, fit_predict(m, syn, gen)) for m in ("raw", "isotonic", "logreg_l2")},
                     os.path.join(a.out, "reliability_generated.png"), "Generated worlds (fit on synthetic)")
    yd = np.array([r["label"] for r in dev], float)
    reliability_plot({m: (yd, fit_predict(m, syn, dev)) for m in ("raw", "isotonic")},
                     os.path.join(a.out, "reliability_dev_contaminated.png"), "Dev (CONTAMINATED: reported only)")

    with open(os.path.join(a.out, "calibration_report.json"), "w") as f:
        json.dump(report, f, indent=1, default=str)
    print(json.dumps({k: report[k] for k in ("population_sizes", "grouped_cv_synthetic", "transfer_to_generated",
                                             "transfer_to_dev_contaminated", "raw_non_monotone_steps",
                                             "correlated_evidence")}, indent=1, default=str))


if __name__ == "__main__":
    main()
