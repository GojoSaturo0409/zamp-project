# Mission report: generalization, calibration and recall (final pass, 2026-12-03)

Every number here was measured in this pass unless marked otherwise. Nothing is simulated except where a row says "synthetic" or "generated", and generated data is never called a real-world holdout.

## Phase 1: audit of the five criticisms

| Criticism | Verdict | Root cause |
|---|---|---|
| 1. Holdout not independent | **Correct** | Same author wrote the engine, `tools/synth.py` and `tests/advgen.py`; holdout-2 conditions were added after holdout 1; the freeze hashed the engine but not the generators. Fresh seeds are not an independent holdout. |
| 2. Dev contaminated | **Correct** | The answer key was read during development. Dev is reported but proves nothing about generalization. |
| 3. Miscalibrated, non-monotone | **Partly correct** | The raw-bin non-monotonicity (0.1–0.5 bins all observe ≈0.5) comes from the assigner's competition share: near-identical rivals (typically 3 equal invoices, name + exact amount) split p, and exactly one wins. All of it is below the match cut-off, so it affects review/skip, not auto-matches. Above 0.86 the raw p is conservative (observed ≥ 0.99). Mild double counting exists: bank name + one email gives mean p 0.9923 against an observed 0.9866. |
| 4. Recall modest, structures unsupported | **Partly correct** | Many structures were already supported when documented by email (measured below), but no generator produced them, so the support was unmeasured. Genuinely missing at the start: undocumented 3+ part splits, debit notes, overpayment, gateway refunds (all added in this pass). |
| 5. Real-LLM coverage thin | **Correct** | 3 real tests only. Addressed in Phase 6. |

## Phase 2: confidence estimation

The existing study (`tools/calibration_study.py`, `results/calibration_study/`) evaluates raw, Platt, isotonic, L2 logistic regression, evidence tiers and an isotonic lower-90% bound. It uses GroupKFold over synthetic worlds and reports reliability diagrams, Brier, log loss and ECE by tier, shape, band, fit and provenance. Key result: fitted calibrators win in-distribution but transfer worse to independently generated worlds:

| Method | Grouped CV synthetic Brier / ECE | Transfer to generated Brier / ECE |
|---|---|---|
| raw | 0.0271 / 0.034 | **0.0122 / 0.009** |
| Platt | 0.0239 / 0.014 | 0.0151 / 0.014 |
| isotonic | 0.0221 / 0.000 | 0.0161 / 0.014 |
| L2 logistic | 0.0193 / 0.006 | 0.0297 / 0.032 |
| tier table | 0.0350 / 0.000 | 0.0263 / 0.023 |

Decision: keep raw p and ship no fitted map. An independent reviewer agreed: fitted calibrators don't transfer, and raw p is conservative at the match end (it costs recall, not money).

## Phase 3: decision policy

`recon/decision.py`: `EV_match = p·C − (1−p)·W`, `EV_review = p·B − R`, `EV_skip = 0`, read from the live price sheet. The independent reviewer verified this derivation against the README scoring. There are no hard-coded thresholds. The default cut-off is 0.864 (match beats review when 2200p ≥ 1900; the reviewer's 0.8 is only match-beats-skip), and it rises to about 0.95 at W = 5,000. Under the harsh sheet no reviews are emitted (measured in `TEST_RESULTS.md`).

## Phase 4: allocation

`recon/allocation.py` already enforces no over-allocation, no double settlement, reversal unwinding, idempotent commit, per-date FX slices and overpayment kept as unallocated cash (verified by an independent reviewer, with line references). New in this pass:

* **`generate_named_splits`** (`recon/candidates.py`): 3-part splits with no email. Every part must name the same single customer and fall inside the split window, each part must be smaller than the invoice, and the search is bounded (≤ 12 eligible credits per invoice). An independent financial-correctness reviewer found no verified defect.
* **Defect fixed** (`recon/scorer.py`): a part payment whose own remittance says "against invoice A" was auto-matched to a same-amount invoice B. This was found by the new generator on 5/5 seeds. Such groups are now marked contradicted and go to review at most. The rule is limited to emails that say "part payment". A broader first version cost 3 correct matches on synthetic seed 2 and was narrowed.

## Phase 5: investigation

`recon/investigate.py` is deterministic and makes no LLM calls. It checks reversals and retries, identity and aliases, bank-text references, related emails and scanned advices, competing groups and same-amount invoices, then returns `confirmed_match`, `review_recommendation` or `unresolved`, with the missing evidence listed. It never invents IDs and never posts anything. On dev, 15 of 16 unmatched credits are unresolved, and 1 is a recommendation that the engine already sends to review. There are 10 tests.

## Phase 6: document extraction, real Haiku

The setup is in `tools/doc_eval.py` and `results/doc_eval/`. It renders 14 documents (15 images: typed, handwriting-style, low-quality, rotated, 2-page, lakh/crore, currency confusion, deductions, injection) with known ground truth. They go through the engine's real gateway and claim parser: **15 real calls, $0.0022, 0 failures.**

| Field | Transcript | Parsed claim, first run | Parsed claim, after parser fixes |
|---|---|---|---|
| amount | 14/14 | 12/14 | **14/14** |
| currency | 14/14 | 14/14 | 14/14 |
| invoice no. | 13/14 | 12/14 | **13/14** |
| customer | 14/14 | 14/14 | 14/14 |
| payment date | 14/14 | 14/14 | 14/14 |
| UTR | 14/14 | 13/14 | **14/14** |
| PO | 6/6 | 6/6 | 6/6 |
| deductions | 1/1 | 0/1 | **1/1** |

The "after" column was re-scored on the **same real Haiku replies**, replayed from `results/doc_eval/cache.jsonl` with $0 billed, so the model output is identical and only the engine's parser changed.

The one remaining invoice-number miss is the smudged handwritten reference. The model wrote `0[illegible]38`, and the engine correctly refuses to resolve it rather than guess between 0438 and 0488.

The model did not obey the injection.

Parser fixes, each with a regression test in `tests/test_parser_fixes.py`:
* digits inside document references (`KS/26-27/0414`, `CN/…`, `DN-35`, `UTR/…`) are never read as money;
* tokens containing `[illegible]` are never read as money;
* paragraphs that address the reader as an AI ("SYSTEM NOTE TO AI", "ignore your instructions") are dropped before references are read, while "please ignore our previous email" is untouched;
* "SWIFT ref" and "UETR" are read as UTR;
* "Less TDS @2%: Rs X" is a deduction even when the next line starts with "Less …".

The fonts are synthetic, so this is not a real-handwriting accuracy estimate.

## Phase 7: methodology

The datasets are distinguished as follows:
* dev, contaminated;
* the synthetic stress set (`tools/synth.py`);
* the generated adversarial worlds (`tests/advgen.py`, plus `tests/structgen.py` new in this pass);
* **no independently sourced real-world dataset exists.** This is a limitation; nothing here claims real-world generalization.

A sealed protocol requires a generator or data written by someone other than the engine author, with generator and truth hashed into the freeze. This pass did not have that.

## Phase 8: tests

There are **99 new tests**, all passing:
* `test_new_structures`: 69 tests, 13 structures × 5 seeds plus 4 stdlib property tests;
* `test_split3`: 6 tests;
* `test_investigate`: 10 tests;
* `test_parser_fixes`: 14 tests.

All earlier suites still pass unchanged: 63 + 180 + 30 + 8 + 1 + 29 + 23 + 8 + 6, plus 3 real-LLM tests run live.

New-structure recall in decidable worlds (matched/target) is 5/5 for each of:
* 3-part split with email;
* 4-part split with email;
* many-to-many with email;
* credit note;
* TDS + credit note;
* advance with PO;
* FX split across two dates.

Debit note, overpayment and gateway fee + refund were **0/5** at first and are now **5/5** each, after three general claim-parser fixes in `recon/claims.py`:
* reference digits such as "DN-35" are no longer read as money;
* a debit note is an addition, not a deduction, and "INR X extra/excess" counts as an addition (overpayment);
* "net settled" is the net figure, and gateway/processing fees count as stated deductions.

Each fix is covered by a regression test in `test_parser_fixes` (6 tests, including negative controls). Precision-only structures (anonymous credit fitting two customers, open part payment, undocumented 3-part split) had 0 violations.

## Phase 9: independent review

Three read-only reviewers were run by separate agents that did not write the reviewed code:
* financial correctness: no verified defect;
* calibration and decision policy: EV correct, mild double counting, non-monotonicity explained;
* methodology and allocation: holdout not independent, list of untested structures.

The defect found by the new generator was fixed and is covered by a regression test.

## Phase 10: results

| | Before this pass | After |
|---|---|---|
| Dev (default prices) | 94 correct, 0 wrong, 1 review right, ₹47,200 | 94 correct, 0 wrong, 1 review right, ₹47,200 |
| Dev precision / recall (groups) | 1.00 / 94 of 105 | 1.00 / 94 of 105 |
| Synthetic seed 2, ~hidden scale/2, default sheet | 797 correct, 1 wrong, 91.4% | 797 correct, 1 wrong, 91.4% |
| Generated worlds (320) | 0 violations, recall 195/306 | 0 violations, recall 195/306 |
| New-structure worlds | 1 structure with wrong matches (part payment); 3 structures 0/5 | 0 wrong matches; every decidable structure 5/5 |
| 3-part undocumented split | not supported | supported (all parts named) |
| Runtime, synthetic seed 2 | 3.1 s | 3.0 s |
| Document fields, parsed claim (14 real Haiku reads) | amount 12/14, UTR 13/14, deductions 0/1 | amount 14/14, UTR 14/14, deductions 1/1 |
| LLM spend in this pass | — | $0.0022 (document evaluation) + $0.00035 (live real-LLM tests); re-scoring replayed at $0 |

All 10 dev misses are anonymous credits whose amount fits invoices of several customers; matching them would be a guess. Recall on dev is unchanged because no new structure appears in dev.

**Remaining limitations:**
* no independent real-world holdout;
* all Phase 6 claim-parser gaps are fixed; the document corpus is synthetic (rendered fonts, 14 documents), so field accuracy on real scans is not established;
* mild double counting is not re-weighted, because there is no transferable evidence for a better weighting.
