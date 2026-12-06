# Adversarial review: Kestrel reconciliation engine

**Scope.** The engine in `recon/` (entry point `solve.py`), as built from `DESIGN.md`. The baseline under review is the first complete build, frozen before any test was written. Every finding below is either reproduced by a test that fails on the baseline and passes on the fix, or measured on data.

**Independence caveat.** The same agent built the engine, wrote the tests and wrote the synthetic generator, so they share blind spots. Two things partly offset this:
- held-out synthetic seed 3 was never used to tune anything;
- the real-model tests used actual `anthropic/claude-haiku-5.5` output on rendered images, not scripted replies.

A reviewer who did not build the engine should still read the "Remaining limitations" section with that in mind.

## Results at a glance

| | Starter `solve.py` | Baseline (first build) | After fixes |
|---|---|---|---|
| Dev score, no LLM | −27,500 (69 ✓ / 31 ✗) | 46,600 (92 ✓ / 0 ✗ / 3 review ✓) | 46,600 (92 / 0 / 3) |
| Dev score, real Haiku | — | 47,584 (94 / 0 / 3), 12 calls, $0.0019 | 47,584 (94 / 0 / 3), cached |
| Dev runtime | <0.1 s | 0.1 s (6.6 s with uncached Haiku) | 0.1 s (cached) |
| Adversarial suite (61 tests) | — | 49 pass / 12 fail | **61 pass** |
| Real-Haiku scan tests (3) | — | not run on baseline | **3 pass** |

**Hidden-scale synthetic runs.** About 1.5× the hidden size: around 3,650 bank lines, 3,500 invoices, 2,900 emails and 154 scans per world, with a fake LLM that waits 2 s per call.

| World | Baseline | After | Δ wrong | Runtime | Peak RSS |
|---|---|---|---|---|---|
| seed 1 | 1,181,889 (92.6%): 2,326 ✓, 3 ✗ | **1,192,889 (93.4%)**: 2,356 ✓, 3 ✗ | 3 → 3 | 31.0 → 32.8 s | 42 → 43 MB |
| seed 2 | 1,203,764 (91.8%): 2,398 ✓, 10 ✗ | **1,227,764 (93.6%)**: 2,416 ✓, 1 ✗ | 10 → 1 | 34.6 → 36.9 s | 43 → 44 MB |
| seed 3 (held out) | 1,157,664 (90.2%): 2,275 ✓, 7 ✗ | **1,171,864 (91.3%)**: 2,296 ✓, 4 ✗ | 7 → 4 | 34.5 → 36.7 s | 43 → 44 MB |

**Worst-case latency.** With 12 s per LLM call (an extreme value), the run finished in **171.9 s**. The 170 s LLM deadline stopped at 131 of 154 scans, the engine finished matching, and nothing crashed.

**Price sheets.** These are the corners of the hidden ranges. Dev has 0 wrong matches under every sheet, before and after. The final engine scores at or above the baseline in all 8 cells.

| World, sheet | Baseline | After |
|---|---|---|
| dev, default | 46,600 | 46,600 |
| dev, lenient (−1000 / −50 / ×30) | 48,250 | 48,250 |
| dev, strict (−5000 / −300 / ×300) | 39,500 | **40,000** |
| dev, mixed (−5000 / −50 / ×100) | 41,000 | **41,250** |
| synth seed 3, default | 1,157,664 | **1,171,864** |
| synth seed 3, lenient | 1,183,079 | **1,193,579** |
| synth seed 3, strict | 1,083,793 | **1,103,293** |
| synth seed 3, mixed | 1,044,014 | **1,054,964** |

**LLM spend for the whole review** was about **$0.0023**: 12 dev calls, 3 adversarial scans and one key check. All replies are cached in `.llm_cache.jsonl`.

## Critical defects (produced wrong matches)

| # | Defect | Failure scenario | Test | Fix |
|---|---|---|---|---|
| C1 | **A bounce returned net of charges survives as a settlement** (Q3) | Credit 23,600 with UTR X; return `RETURN NEFT X` for −23,500. Pairing required equal amounts, so the bounced credit matched the invoice. | `test_09` | `bank._pair_reversals`: a return-looking debit that shares a reference pairs with a credit up to 2% (+₹500) larger. If several fit, all are marked suspect. |
| C2 | **An "explained" deduction was accepted without arithmetic** (Q11, Q14) | "Paid 85,000 … deducted bank charges of Rs.2,000" against a 1,00,000 invoice was accepted as a declared fit, up to 20% short. | `test_52` (4 wordings), `test_52b` | `candidates._declared_fit` now requires paid + stated deduction = invoice total (± bank fee), or the stated % × total = shortfall. The email's stated invoice total must also equal the invoices' total. |
| C3 | **One email vouched for several bank credits** (Q12, Q13). *Found only at scale.* | A scan's UTR identified credit A. A second named credit 6 days later, within the fee tolerance of the same amount, was also linked "by amount", took the scan's invoice, and became a wrong match. | `test_59` (fails on baseline) | `MatchContext._best_amount_hit`: no amount links when a UTR link exists; otherwise at most one credit (named payer, then exact amount, then closest date), and none on a tie. |

## High-risk defects

| # | Defect | Failure scenario | Test | Fix |
|---|---|---|---|---|
| H1 | **Retry after a bounce judged at the wrong date** (Q3, Q7). Caused 10 of 13 synthetic wrong matches. | Fixed-fee customer (identical invoice every 14 days). The payment for invoice A bounces; the retry lands in invoice B's window and was matched to B. | `test_60` (fails on baseline) | `bank._link_retries` marks possible retries; the scorer judges timing at the **better** of the actual and the bounced attempt's date. *First attempt (always use the bounced date) was rejected:* on fixed-fee customers the next regular payment looks like a retry, and seed 1 went from 4 to 8 wrong matches. The tie-producing version is what shipped. |
| H2 | **Invoice-serial collision turned a correct reference into a conflict** (Q13) | `BILL 0412` where KS/25-26/0412 (another customer) and KS/26-27/0412 both exist: −5 "names other invoices", p = 0.92. It passed at default prices by luck and failed at wrong = −5000. | `test_33` (default and strict sheets) | `bank.parse_description`: a bare serial shared by several invoices is narrowed to the identified payer, or dropped. |
| H3 | **Correction emails: the negated reference counted as a positive one** (Q12) | "…was against 4302, **not 4301**": the claim cited both, two equal invoices tied, and nothing matched. | `test_29` | `ClaimBuilder._negated_spans` removes references after *not / instead of / wrongly quoted / rather than*. Corrections about a UTR or amount count as "paid". |
| H4 | **Concurrent LLM calls could exceed the budget** (Q16) | Reservation used a fixed $0.0006 estimate. With calls really costing $0.02 and 10 workers, spend reached $0.38 against our $0.20 cap. | `test_37` | `LLMGateway`: the first call runs alone to calibrate, then each reservation uses max(configured, 1.25 × observed average cost). |

## Medium-risk defects

| # | Defect | Test | Fix |
|---|---|---|---|
| M1 | "Aug-2026" in an email read as invoice serial 2026 | `test_57` | `_is_serial_reference`: letter prefixes must be invoice-number prefixes learned from the ledger (e.g. `KS`) or reference words; years after month or FY words are skipped |
| M2 | "PO-7094" read as invoice serial 7094, which tied two equal invoices | `test_58` | same check |
| M3 | FX invoice paid in two credits was converted at one date (Q10) | `test_47` | `fit.fit_lines` converts each line back at its own day's rate; split search widens the FX range |
| M4 | A customer whose name contains a non-customer word ("**Capital** Foods") had its payments excluded | `test_04` | `_non_customer_keyword` ignores a keyword that is part of the identified payer's own name |
| M5 | Trading names given only in email signatures ("QuickBuy (a unit of …)") were not learned | `test_05` | New `LearnAliases` pipeline stage, run before bank classification |
| M6 | Payment-status recall: "payment … made today" and correction emails were classed as "none" | `test_29`, `test_58` | Wider `PAID_RE`; correction emails inherit "paid" |

**Process defects in this review**, also corrected:
- The first version of `test_59` could not fail: it put the second credit outside the claim window, and it passed on the baseline. I rebuilt it from the actual synthetic case and confirmed it fails on the baseline.
- A throw-away probe script silently loaded the current engine when asked for the baseline. `tools/stress.py` itself was verified to load the engine it is given.

## The 25 questions: findings

| Q | Question | Result | Evidence |
|---|---|---|---|
| 1 | Customer wrongly identified through a shared prefix | No defect. A prefix that fits several customers is *ambiguous* and never counts as identity; truncation counts only at the end of a run. | `test_01`, `test_02` |
| 2 | Promise settles an invoice | No defect. A promise contributes at most +0.3 log-odds. | `test_06`, `test_07`, `test_08` |
| 3 | Bounced payment survives | **C1, H1 fixed** | `test_09`, `10`, `11`, `46`, `56`, `60` |
| 4 | Duplicates settle several invoices | No defect | `test_13`, `14`, `48` |
| 5 | Bank line in two groups | No defect. Enforced by the assigner *and* independently in `validate.finalize`. | `test_15` (25 random worlds) |
| 6 | Invoice over-settled | No defect. Each invoice appears in at most one group; partial payments with no completing payment stay unmatched. | `test_15`, `test_54` |
| 7 | Equally plausible totals | No defect. Shares of belief split, so ties go to review or stay unmatched. | `test_16`, `17`, `18a`, `18b`, `22`, `53` |
| 8 | Split across customers | No defect | `test_19` |
| 9 | Arbitrary batch subsets | No defect found. Unsupported extra invoices are penalised and rival subsets compete. | `test_22`, `23`, `41` |
| 10 | FX tolerances wrong | **M3 fixed**. Wrong-day rates and above-market receipts are correctly rejected. | `test_24`, `25`, `26`, `47` |
| 11 | Fee + gateway double-counted | No defect in the fit rules (they are alternatives). **C2** was the real double-explanation path. | `test_27`, `28`, `52` |
| 12 | Contradictory emails | **H3, C3 fixed** | `test_29`, `30`, `59`, real `r3` |
| 13 | Wrong reference overrides customer evidence | **H2 fixed**. Another customer's invoice is never settled. | `test_31`, `32`, `33` |
| 14 | LLM hallucinations reach the ledger | No defect. The model only transcribes; IDs come from the ledger; claims never settle without a fitting credit. | `test_34`, real `r2` |
| 15 | Prompt injection | No defect. Haiku did not follow the injection *and* the design would not let it matter. | `test_35`, `36`, real `r1` |
| 16 | Concurrency exceeds the LLM budget | **H4 fixed** | `test_37` |
| 17 | LLM failures break the pipeline | No defect. Raising, empty, garbage and hung LLMs all give the no-LLM result. | `test_38`, `38b` |
| 18 | Assigner picks incompatible groups | No defect. Groups are disjoint by construction, re-checked at output. | `test_15` |
| 19 | Review decisions economically optimal | Correct by construction: `DecisionPolicy` takes the larger of EV(match) and EV(review), computed from `prices`. | `test_40`, `41`, price sweep |
| 20 | Confidence calibrated | **Under-confident** (see below). Deliberately not re-tuned. | `tools/calibration.py` |
| 21 | Dev-specific code | None in the engine. One dead set of year literals was removed. Invoice prefixes, aliases and trading names are all learned from the input. | grep audit |
| 22 | Hidden-scale runtime > 5 min | No: 33–37 s at 1.5× hidden scale; 172 s in the 12 s/call worst case. | `tools/stress.py` |
| 23 | Memory growth | No: peak RSS 44 MB | `tools/stress.py` |
| 24 | Malformed inputs crash | No defect. Bad numbers, dates, columns and encodings, missing files, empty dirs. | `test_42`, `43` |
| 25 | Output violates the schema | No defect | `test_15`, `validate.GROUP_SPEC` |

**Calibration** (dev plus synthetic seeds 1 and 2; groups the engine emitted):

| p bucket | n | mean p | exactly right |
|---|---|---|---|
| 0.33–0.50 | 98 | 0.46 | 0.83 |
| 0.50–0.70 | 106 | 0.58 | 0.99 |
| 0.70–0.80 | 24 | 0.75 | 0.79 |
| 0.80–0.864 | 36 | 0.82 | 0.97 |
| 0.864–0.90 | 231 | 0.88 | 0.96 |
| 0.90–0.95 | 984 | 0.92 | 1.00 |
| 0.95–0.99 | 490 | 0.97 | 1.00 |
| ≥ 0.99 | 3,171 | 0.999 | 0.999 |

## Adversarial suite

`tests/test_adversarial.py` has 61 tests; `tests/test_real_llm.py` has 3 tests against real Haiku. Each test docstring carries its category tags.

| Category | Tests |
|---|---|
| [C] looks obvious, is wrong | 01, 02, 03, 07, 09, 13, 14, 19, 22, 24, 25, 27, 32, 34, 35, 36, 48, 52, 54, 55, 56, 57, 58, 59, r1, r2 |
| [D] looks unlikely, is right | 04, 05, 10, 12, 18a, 20, 23, 26, 29, 31, 33, 45, 46, 47, 49, 50, 51, 52b, 60 |
| [E] identical amounts | 16, 17, 18a, 18b, 22, 53 |
| [F] leave unmatched | 01, 02, 03, 06, 07, 08, 09, 16, 18b, 19, 21, 24, 25, 27, 28, 35, 36, 53, 54, 55, r1 |
| [G] needs review | 11, 16, 17, 18b, 30, 41, r3 |
| [X] several interacting anomalies (21 tests) | 08, 10, 20, 26, 29, 30, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 56, 59, 60, r3, plus the 25-world fuzz in 15 |

Run:
- `python -m unittest discover tests`
- `KESTREL_KIT=<other kit> python -m unittest tests/test_adversarial.py` runs the same tests against another engine.
- `OPENROUTER_API_KEY=… python -m unittest tests/test_real_llm.py` runs the real-Haiku tests.

## Remaining limitations

1. **A wrong but valid reference from the same customer, for an identical amount, cannot be detected.** This is 3 of the remaining synthetic wrong matches: a fixed-fee customer's email quotes the neighbouring invoice number, and that number exists, belongs to them and has the same amount. Nothing in the data contradicts it.
2. **Under-confidence costs points under strict price sheets.** The 0.90–0.95 bucket is 100% right but falls below the 0.952 match threshold at wrong = −5000 (dev strict: 80 matched out of 105). A fitted mapping from p to observed accuracy would recover this. I didn't apply it because the hidden set contains behaviours none of these worlds model, and over-confidence is the expensive direction.
3. **Unidentified credits with round amounts, or only a fee-fit, stay unmatched** (dev B0067, B0072, B0106, B0108–B0110). So do batches with no payer, reference or document (B0093, B0102). On dev that is 8 groups. They were all right in dev; at hidden scale, round amounts like 70,800 recur across customers, so matching them on amount alone is not safe.
4. **Shapes supported only when documented:** splits of 3 or more credits, many-to-many groups and partial balances carried forward are generated only when the payer's emails state the transfer amounts and exactly one subset adds up (`generate_documented_groups`, added in the completion pass). Undocumented, they stay unmatched.
5. **Haiku sometimes adds commentary** after a transcript (it did on the injection scan). The commentary is parsed as data, and it is harmless because a claim needs a fitting credit to matter, but it is noise. A stricter output contract or a post-filter would tidy it.
6. **The real-model coverage is small:** the 11 dev scans (clean, typed) and 3 rendered adversarial scans. Handwritten or multi-page advices are untested.
7. **Multilingual reading is lexicon-first.** 15 languages are read offline. Anything else needs the harness LLM, and with no model there is no evidence. The lexicon covers payment phrases, not free-form explanations.
8. **The synthetic generator shares the engine author's assumptions.** Its gains are evidence of robustness, not proof of hidden-set performance.

## Changes since DESIGN.md
- Added a `LearnAliases` stage (Template Method pipeline) that reads signatures before bank lines are identified.
- Added fit rule `fit_lines` for per-line FX conversion.
- Added retry linking in `bank.py`.
- Single-credit claim linking.
- Calibrated LLM budget reservation.
- Real-model and synthetic tooling: `tests/test_real_llm.py`, `tools/synth.py`, `tools/stress.py`, `tools/calibration.py`.
