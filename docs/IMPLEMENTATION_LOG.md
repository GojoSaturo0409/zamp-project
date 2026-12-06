# Implementation log

In the order the work was done. Measured numbers are in `TEST_RESULTS.md`; this log says what changed and why.

**This is not production-ready.** See `PLATFORM_ROADMAP.md`, Phase 1.

## Constraints kept throughout

- `solve.py` keeps its interface. `run.py` and `llm.py` are not modified.
- No hardcoding for the dev data. Every rule is stated generally and tested on synthetic and generated worlds.
- Test meanings are not changed to make the engine pass. Where a test was corrected, the reason is written in the test and below.
- The sealed holdout is never used for tuning. Each run is made once, after a recorded freeze.
- The OpenRouter key is never written to a file. `--no-cache` was not run, at the user's request.
- `decisions.md` is the user's to write. It was not written.

## Pass 1: worst-case catalogue (tests 064–201)

1. **Tests first.** Each ID in `WORST_CASES.md` was written as a test in `tests/test_worst_cases.py`, then the engine was fixed until it passed.
   - Bank-line patterns: SB INT, MF/folio, cash deposit, RET/RECALL/A-C closed.
   - Duplicates are flagged before reversals are paired.
   - Returns are allowed net or gross of charges.
   - Whole-word identity matching; "named stranger" penalty.
   - Negation-aware hints; "not an invoice payment" status; retractions; spaced references; quoted-history stripping; "net INR X" versus "INR Y less …"; several stated deductions.
   - The UTR rule exempts returned UTRs; any-size batches listed in an email; per-transfer bank fee on splits.
   - Run deadline; isolated stages; scan dedupe by SHA-256; LLM gating by settled senders.
   - Per-column date order; currency aliases; FX outlier drop.
2. **Generator** (`tests/advgen.py`): 8 conditions added, plus a `decidable` flag on every world. It found 7 engine bugs (wc_188–194) and 5 generator bugs (fixed in the generator).
3. **Test corrections in pass 1** (each recorded in the test):
   - frozen-dataclass patching in RUN-02;
   - EV-02 thresholds include the review option;
   - TM-06 had an invoice outside the README window;
   - SC-08 needs identical bytes;
   - EM-12: bare "cr" is credit, not crore.
4. **First freeze and holdout run 1.** Generated seeds 50000–50299 and synthetic seed 9. One violation, seed50091: a bounced parent payment's email supported a stranger's line. Fixed after the holdout, with regression wc_201. Holdout run 1 was not used for any other change.

## Pass 2: completion of the open items (tests 202–243)

All 40 IDs that were limitation, not covered, partial or "not-wrong" now have a test that asserts the expected outcome, and every one passes. Four existing tests were strengthened from "never wrong" to "must match": wc_138 (AL-02), wc_165 (EM-14), wc_173 (SC-09) and wc_176 (RF-06).

| Area | Change | Files |
|---|---|---|
| BK-08 | A return or chargeback debit smaller than a credit carrying the same reference marks that credit suspect | `recon/bank.py`, `recon/config.py` |
| BK-10 | A gateway chargeback, refund or adjustment debit marks the same gateway's following settlements suspect | `recon/bank.py` |
| EV-04 | An anonymous credit in a format with no rail word, seen fewer than 3 times, is suspect | `recon/bank.py` |
| TM-04 | A bank line quoting an invoice number in our format that is not in the file is suspect | `recon/bank.py` |
| ID-11 / ID-14 / ID-15 | Rail-word names; duplicate records merged into one entity; spelling-insensitive folding as a weaker fallback | `recon/identity.py` |
| DD-04 / DD-06 / DD-07 / FX-10 / AM-11 | Declared fit extended: additions (interest), invoice-currency deductions, a gateway fee on a stated net, and claims with no paid figure (total − stated deductions, never for disputed reasons) | `recon/candidates.py`, `recon/claims.py` |
| AL-02 / AL-09 / AL-10 / #3 | `generate_documented_groups`: groups of 2–6 credits where every credit equals a stated transfer amount and exactly one subset adds up; FX included | `recon/candidates.py`, `recon/scorer.py` |
| AL-13 | A parent paying a listed batch across subsidiaries. This is a deliberate, narrow exception to the README's single-customer rule. | `recon/scorer.py`, `recon/validate.py` |
| EM-13 | "on 3/8" (day-first, after a date cue), dd/mm/yy, "the 3rd" | `recon/text.py` |
| EM-14 | One claim per UTR when the parts name disjoint invoices; a full UTR plus a reference counts as paid | `recon/pipeline.py`, `recon/claims.py` |
| SC-07 | OCR confusion repair (O→0, l→1) inside digit-bearing tokens of image transcripts only | `recon/claims.py` |
| SC-11 | Downscale images over 2000 px or 1.5 MB before sending (Pillow, optional) | `recon/llm_gateway.py` |
| FX-09 | The engine parses half-even | `recon/money.py` |
| T4 | A domain alias needs the email to quote the customer's own invoice or PO | `recon/claims.py` |
| T6 / T16 / r10 / model handle / dispatcher | Replay cache; CSV escaping; DB-shared tool budget; model looked up by name on resume; outbox leases and atomic attempts | `finops/` |

**Test corrections in pass 2.** Each was a design error in the new test, not a change of meaning:

- **wc_102:** I added a same-amount rival invoice, then reverted it. The catalogue's ID-01 does not include one.
- **wc_207 (ID-11):** the anonymous line B3 matched the rival invoice I had added, through the existing rule for an anonymous exact specific amount. The assertion was narrowed to the ID-11 claim: B3 is not read as NEFT Enterprises.
- **wc_229 (T4):** the first version could not tell poisoning apart from the anonymous-amount rule. The rewrite adds a same-amount rival, so only identity can choose, plus a positive control.

**Regressions found and fixed in pass 2:**

- **Crash:** a claim with no amount crashed `_best_amount_hit`. `solve()` caught it and returned empty, so it was found only by the tests.
- **wc_133 and wc_190 (disputed deductions):** both started matching through the new no-paid-figure link. Disputed reasons are now excluded from that link.

## Multilingual remittances (`recon/translate.py`)

Requested as "use some free API for translation". It was built offline first, because:

- customer emails are private, and a free public API keeps what it is sent;
- the grading environment may have no network.

| Layer | Status | What it does |
|---|---|---|
| Offline lexicon and native-digit conversion for 15 languages | Always on | Translates known payment phrases in place |
| The harness LLM | Budgeted | Translates only text the lexicon could not read |
| A LibreTranslate-compatible API | Opt-in (`KESTREL_TRANSLATE_URL`) | Its test uses a local fake server; no request leaves the machine |

The generator gained `foreign_language_email` (Hindi with Devanagari digits, Gujarati, Tamil, Spanish, German).

## Generator, pass 2

- 4 conditions were added on a third random stream, so earlier worlds keep their seeds.
- 4 exclusions were lifted: `tds_email` and `dispute_short` with `batch` and with `bank_fee`.
- 2 generator bugs were found and fixed in the generator: a decidability label, and re-pricing after a duplicate copy. There were no engine violations.

## Second freeze and holdout run 2

Fresh seeds that had never been run: generated 60000–60299 and synthetic seed 11.

The freeze is in `FREEZE2.json`: recon `55ade9df…`, finops `bd0327cf…`, frozen at 2026-12-03T22:29:31.

| Dataset | Result |
|---|---|
| Generated worlds | 300 worlds, 227 with five or more conditions, 35 undecidable; **0 precision violations**; target recall 211/330 |
| Synthetic seed 11, default sheet | 3,552 invoices, 3,753 lines; 2379 correct, 4 wrong |
| Synthetic seed 11, lenient sheet | 2399 correct, 5 wrong |
| Synthetic seed 11, harsh sheet | 2291 correct, 3 wrong, no reviews |

Each synthetic run took about 44 s, with 179 LLM calls for $0.032. Nothing was changed after this run.
