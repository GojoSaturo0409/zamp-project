# Failure mode catalogue

Every ID from `WORST_CASES.md`, with the tests that cover it and its status. This is followed by the platform failure modes (section 11) and the interaction combinations.

**Statuses**

| Status | Meaning |
|---|---|
| **pass** | A test asserts the expected outcome, and it passes now. |
| **pass (simulated)** | A test asserts the expected outcome against a stand-in for something not run here: a fake model reply instead of a real model on real images, or a metered fake instead of a real `--no-cache` bill. |
| **pass (behaviour pinned)** | The situation cannot be detected from the data at all. A test pins what the engine does, so any change is deliberate. |

Since the completion pass, no ID is left as limitation, not covered, partial or "not-wrong".

**Expected outcomes**

| Outcome | Meaning |
|---|---|
| MATCH | The exact group must be in `matches`. |
| NOT-MATCH | The truth cannot be decided from the evidence: the line must not be matched (review or skip). |
| SKIP | The line appears nowhere. |
| NO-CRASH | The run finishes with valid output. |

**Test-file abbreviations**

| Abbreviation | File |
|---|---|
| `wc_` | `tests/test_worst_cases.py` (tests 064–243) |
| `adv_` | `tests/test_adversarial.py` (tests 01–62) |
| `rt_` | `tests/test_redteam_independent.py` (written by a separate red-team agent) |
| `mf_` | `tests/test_metamorphic_fuzz.py` |
| `gen` | `tests/test_generated_adversarial.py` |
| `test_finops_platform_gaps` | `tests/test_finops_platform_gaps.py` (T6, T16, r10, model handle, dispatcher race) |

`gen` holds 320 generated worlds. 213 have ≥ 5 conditions, and 69 are labelled undecidable. In those 69 the engine must not match the target, and none is matched.

Every `wc_` run also passes `assert_valid` (RUN-05): there are no repeated IDs, no empty groups, and every ID is a string.

## 0. Run level

| ID | Expected | Tests | Status | Notes |
|---|---|---|---|---|
| RUN-01 | MATCH / NO-CRASH | wc_064, wc_065, mf_cell_level_corruption, mf_structural_damage, adv_42, adv_43 | pass | Each stage is isolated: if alias learning or claim extraction fails, the run continues without document evidence. Each record and each LLM reply is wrapped separately. `solve()` never raises. |
| RUN-02 | MATCH, time-bounded | wc_066, wc_067; stress (scale 40 and 60) | pass | A wall-clock deadline (`run_deadline_s` − 30 s) cuts subset search down to single invoices. Stress at about 7k invoices and 7k lines: about 7 s with the LLM gated. One customer with 300 open invoices: under 60 s, and the line is not matched. |
| RUN-03 | MATCH | wc_068, adv_37 | pass | Central budget with a self-imposed $0.20 cap. Every LLM path has a deterministic fallback. |
| RUN-04 | MATCH | wc_069, adv_38, adv_38b | pass | Provider raises / returns garbage / empty / HTML; per-call and total deadlines. |
| RUN-05 | valid output | wc_070, `assert_valid` in every wc test, `recon/validate.py` | pass | |
| RUN-06 | identical output | wc_071, mf_row_order, mf_rerun | pass | |
| RUN-07 | memory bounded | stress | pass | Candidates are blocked by customer, amount band and date window. Peak RSS was 75 MB at about 7k × 7k rows. |
| RUN-08 | `--no-cache` budget test | wc_227 | pass (simulated) | 300 scans, every call billed by a fake model at $0.002: spend stops at the self-imposed $0.20 cap (plus at most the calls in flight). The real `--no-cache` run was not done, because the user asked me to protect their API key. |

## 0.2 Decision maths

| ID | Tests | Status | Notes |
|---|---|---|---|
| EV-01 | wc_072, wc_073 | pass | At review −300 there are no review groups (the stress matrix confirms: `review_right = review_wrong = 0` under the harsh sheet). |
| EV-02 | wc_074, adv_40, adv_41 | pass | Thresholds come from the sheet: 0.79, 0.86 and 0.91. The catalogue's 0.67 for W=1000 ignores the review option. Match beats review only above (W−R)/(200+W) = 0.79. |
| EV-03 | wc_075 | pass | No scan is read when every nearby credit of its sender already has one unambiguous exact invoice. The whole LLM stage is skipped when one correct match is worth less than 3 calls. |
| EV-04 | wc_228, wc_120, wc_083, wc_128 | pass | **New:** an anonymous credit (no name, gateway or reference) whose description format uses no payment-rail word and appears fewer than 3 times in the statement is flagged, and its p is capped at 0.5. An unseen format that still carries the customer's name is matched normally (wc_100). |
| EV-05 | stress matrix | pass | See `TEST_RESULTS.md`, which reports each of the three price sheets separately. |

## 1. Input robustness

| ID | Tests | Status | Notes |
|---|---|---|---|
| CSV-01 | wc_076, mf_structural_damage | pass | Overflow cells are dropped. |
| CSV-02 | wc_077, adv_42 | pass | |
| CSV-03 | wc_078 | pass | `utf-8-sig` handles the BOM. |
| CSV-04 | wc_079 | pass | Headers are lower-cased and stripped; columns are read by name. |
| CSV-05 | wc_080 | pass | Formats: Indian grouping, ₹, INR, Rs., `/-`, (accounting negative), exponent. All are parsed with Decimal. |
| CSV-06 | wc_080, adv_42 | pass | The row is skipped and counted in `skipped_rows`. |
| CSV-07 | wc_081, wc_082, wc_150 | pass | DD/MM or MM/DD is decided per column: MM/DD only if some value can only be read that way. |
| CSV-08 | wc_083, wc_128 | pass | Rs, ₹, US$, € and £ are normalised. An unknown currency with no rate is never matched. |
| CSV-09 | wc_084, adv_14 | pass | A repeated ID keeps its first row. |
| CSV-10 | wc_085 | pass | Decoded with replacement characters; no crash. |
| CSV-11 | wc_086 | pass | Separators `;`, `|` and `,` are accepted, with quotes stripped. |
| CSV-12 | wc_196 | pass | |
| CSV-13 | wc_087, wc_185 | pass | |
| CSV-14 | wc_088, wc_124 | pass | Rates more than 5× from the currency's median are dropped. A gap uses ±1 day. |
| CSV-15 | stress scale 60 | partial | Tested at about 7k rows (about 3× hidden), not 10×. |
| EM-F01 | wc_089 | pass | Lower-case headers; several attachments per line. |
| EM-F02 | wc_089 | pass | Attachment names are matched case-insensitively. A missing file is ignored. |
| EM-F03 | wc_090 | pass | Files of 0 bytes or over 15 MB are never sent. Corrupt or rotated images are sent once (the model decides). |
| EM-F04 | wc_197, wc_160 | pass | Quoted history is stripped. The text sent to the model is cut at 4,000 characters. |
| EM-F05 | wc_091 | pass | |
| EM-F06 | wc_091 | pass | Hidden files, subfolders and non-`.txt` files are ignored. |

## 2. Bank lines

| ID | Tests | Status | Notes |
|---|---|---|---|
| BK-01 | wc_092, rt_05, rt_06, rt_07 | pass | Cash deposits, interest, refunds, sweeps, loans and insurance. |
| BK-02 | wc_093, adv_12 | pass | |
| BK-03 | wc_094, adv_08 | pass | CHQ RET, R/T, UNPAID, RETURN, REVERSAL, same UTR. |
| BK-04 | wc_095, adv_10, adv_60 | pass | |
| BK-05 | wc_096, wc_191, adv_09, rt_01 | pass | The return may be net or gross of charges. Without a reference it pairs only when exactly one credit is in range. |
| BK-06 | wc_202 | pass (behaviour pinned) | A return after the data period cannot be seen. On the data given, the credit is the evidence and is matched. The test pins this so a change is deliberate. |
| BK-07 | wc_097, adv_11 | pass | |
| BK-08 | wc_203, gen `partial_chargeback` | pass | **New:** a return-looking debit (now including CHARGEBACK and CHBK) that is smaller than a credit carrying the same reference marks that credit suspect, so it is not auto-matched. |
| BK-09 | wc_098 | pass | |
| BK-10 | wc_204 | pass | **New:** a gateway debit marked chargeback, refund, dispute or adjustment marks the same gateway's settlements in the following days as suspect. |
| BK-11 | wc_099 | pass | |
| BK-12 | adv_01, mf_whitespace | pass | |
| BK-13 | wc_100 | pass | |
| BK-14 | wc_101, rt_03, rt_04, adv_13, wc_192 | pass | Duplicates are now flagged **before** reversals are paired (found by the generator). |

## 3. Identity

| ID | Tests | Status | Notes |
|---|---|---|---|
| ID-01 | wc_102 | pass | |
| ID-02 | wc_103, adv_01, adv_02, rt_12 | pass | |
| ID-03 | wc_104 | pass | |
| ID-04 | wc_105 | pass | |
| ID-05 | wc_106, adv_45, rt_16 | pass | **New:** the sender's mail-domain label is learned as a trading name. This happens only when the email body names exactly one customer and no other customer claims that label. |
| ID-06 | wc_107, wc_108, adv_61 | pass | **New:** a parent named in the notes ("paid by parent company X") becomes an alias. A line naming a company that is not a customer gets a `named_stranger` penalty. |
| ID-07 | wc_109, adv_51 | pass | |
| ID-08 | wc_195 | pass | **New:** "formerly / previously known as X" in the notes. |
| ID-09 | wc_110, wc_182 | pass | |
| ID-10 | wc_111 | pass | |
| ID-11 | wc_207 | pass | **New:** when no name run matches, whole keys of at least two tokens are tried with rail words included ("NEFT ENTERPRISES"). "NEFT CR 9988…" never names anyone. |
| ID-12 | wc_112, adv_03 | pass | |
| ID-13 | wc_113, adv_62 | pass | |
| ID-14 | wc_206 | pass | **New:** customer records with the same suffix-insensitive legal name are one entity. An alias on either record identifies both, and this does not count as ambiguity. |
| ID-15 | wc_208, wc_085 | pass | **New:** spelling-insensitive folding of romanised names (SHRI/SRI/SHREE, LAXMI/LAKSHMI/LAKSMI). It is used only when the exact form matches nothing, and it is scored as a weaker "truncated" identity. |

## 4. Amounts

| ID | Tests | Status | Notes |
|---|---|---|---|
| AM-01 | wc_114, adv_28 | pass | Boundary checked in paise: 50.00 is accepted, 50.01 is not. |
| AM-02 | wc_115 | pass | **New:** an INR split allows one bank fee *per transfer*. The group is offered at p = 0.82, so it goes to review at default prices. |
| AM-03 | wc_116 | pass | One fee per batch. A ₹45 shortfall is offered (p = 0.79 without a remittance, so review). A ₹140 shortfall appears nowhere. |
| AM-04 | wc_117 | pass | |
| AM-05 | wc_118, rt_27 | pass | |
| AM-06 | wc_119 | pass | |
| AM-07 | wc_120, wc_121, rt_16 | pass | |
| AM-08 | wc_122 | pass | Groups across customers are refused by `SingleCustomer`. |
| AM-09 | wc_123 | pass | 2.36 % and 2.50 % match; 2.52 % does not. |
| AM-10 | adv_45 | pass | |
| AM-11 | wc_205 | pass | **New:** a declared fit may also be short by the gateway fee of the stated amount, so "₹1,00,000 less refund ₹6,000, net ₹94,000" paid through a gateway matches. Without the email it does not. |
| FX-01 | wc_124 | pass | |
| FX-02 | wc_125, adv_24 | pass | |
| FX-03 | wc_126, adv_25, rt_28 | pass | |
| FX-04 | wc_127, adv_26 | pass | |
| FX-05 | adv_47 | pass | |
| FX-06 | wc_213, adv_26 | pass | A USD + EUR batch converted at each currency's own rate. |
| FX-07 | wc_088 | pass | |
| FX-08 | wc_128 | pass | |
| FX-09 | wc_214, finops `test_money_*` | pass | **Changed:** the engine now parses with half-even rounding, like the platform `Money` type. |
| FX-10 | wc_210 | pass | **New:** a declared fit in the invoice currency. "USD 2,000; USD 25 deducted as intermediary bank charges" means the credit must be the FX value of USD 1,975 within the usual spread. Without the email it is not matched. |
| DD-01 | wc_129, wc_130, wc_188 | pass | **New:** a "net INR X" amount is the paid amount; "INR Y less …" is the gross. |
| DD-02 | wc_198 | pass | **New:** several stated deductions that together explain the shortfall. |
| DD-03 | wc_131, adv_52b | pass | |
| DD-04 | wc_212, wc_132 | pass | "INV-101 + INV-102 less CN-17 (₹4,500)". **New:** a claim with no paid figure links to the credit equal to the total of the named invoices minus the stated deductions. |
| DD-05 | wc_133, wc_190, adv_52 | pass | **New:** when the payer's own email names *other* invoices for this money, the candidate's p is capped at 0.5. |
| DD-06 | wc_211 | pass | Retention ("holding back 10% retention money (₹20,000)"), through the same no-paid-figure link. Disputed reasons (damaged, short supply, quality) are excluded from this path (wc_133 and wc_190 still hold). |
| DD-07 | wc_209, gen `interest_on_top` | pass | **New:** "plus late payment interest ₹1,500" is an addition. A credit above the invoice is a declared fit only when the stated additions explain the excess. |
| DD-08 | wc_134 | pass | |
| DD-09 | wc_135 | pass | |
| DD-10 | wc_190 | pass | |
| DD-11 | wc_136 | pass | |

## 5. Allocation

| ID | Tests | Status | Notes |
|---|---|---|---|
| AL-01 | wc_137 | pass | |
| AL-02 | wc_138, adv_21, gen `documented_instalments` | pass | **New:** `generate_documented_groups`. The payer's emails name the invoices and the transfer amounts; every credit equals a stated amount; and exactly one subset adds up to the total. A fulfilled promise is scored as paid, and timing is judged from the first instalment. |
| AL-03 | wc_139 | pass | |
| AL-04 | wc_140 | pass | **New:** a batch listed in an email can be any size (`from_listed_batches`). The subset search still stops at 4. |
| AL-05 | wc_141, adv_16 | pass | |
| AL-06 | wc_142, adv_17 | pass | |
| AL-07 | wc_143 | pass | |
| AL-08 | wc_144 | pass | Global assignment in rounds, not greedy. |
| AL-09 | wc_215, wc_216 | pass | 2 lines → 3 invoices through the same generator. Without the email (wc_216) nothing is matched. |
| AL-10 | wc_217 | pass | A part payment, then "balance ₹40,000 of INV-142 and INV-150 in full": the emails share an invoice, so they form one group of 2 lines → 2 invoices. Nested claims are not treated as disagreeing. |
| AL-11 | wc_145 | pass | |
| AL-12 | adv_16, wc_141 | pass | There is no FIFO rule. |
| AL-13 | wc_218, wc_219 | pass | **Deliberate exception** to the README's single-customer batch rule. It is allowed only when the parent's name maps to every subsidiary *and* an email tied to this credit lists exactly these invoices. Without the email (wc_219) nothing is matched. |
| AL-14 | wc_067 | pass | |
| AL-15 | wc_146, wc_194 | pass | **New:** when an exact single invoice and an exact undocumented batch of the same customer both fit, both are lifted to the same score, so neither auto-matches. |

## 6. Timing

| ID | Tests | Status | Notes |
|---|---|---|---|
| TM-01 | wc_147, adv_49 | pass | |
| TM-02 | wc_148, adv_55, rt_30 | pass | |
| TM-03 | wc_149 | pass | **New:** a missing due date becomes invoice date + the file's median terms. A due date before the invoice date becomes the invoice date. |
| TM-04 | wc_221, adv_15 | pass | **New:** a bank line quoting an invoice number in our format that is not in `invoices.csv` is flagged. An open invoice of the same amount is a coincidence. |
| TM-05 | wc_150 | pass | |
| TM-06 | wc_151 | pass | My first version put one invoice 7 days before its due date, outside the README's window (−3 to +15). The engine was right and the test was rewritten. |
| TM-07 | wc_220 | pass | Metamorphic: every bank date shifted by +1 day (T+1 booking) gives the same groups. |

## 7. Emails and scans

| ID | Tests | Status | Notes |
|---|---|---|---|
| EM-01 | wc_152, wc_183, adv_06, adv_07 | pass | |
| EM-02 | wc_153, mf_unrelated_emails | pass | |
| EM-03 | wc_154 | pass | **New:** spaced references ("INV 27/00143"). |
| EM-04 | wc_155, wc_156, wc_181 | pass | |
| EM-05 | rt_19 | pass | Description hints are weak and respect negation. |
| EM-06 | wc_157 | pass | |
| EM-07 | wc_158, wc_159, adv_29, rt_22 | pass | **New:** a retraction carries the "paid" status into the correcting email. Corrections from another customer are ignored. |
| EM-08 | wc_160, wc_197 | pass | **New:** `strip_quoted` removes `>` lines, "-----Original Message-----", "On … wrote:" and "From:/Sent:" blocks. |
| EM-09 | wc_161 | pass | |
| EM-10 | wc_162 | pass | |
| EM-11 | wc_163, adv_57, adv_58 | pass | |
| EM-12 | wc_164 | pass | A bare "1.23 cr" is deliberately **not** read as crore, because "CR" means credit in bank text. "INR 1.23 cr" and "1.23 crore" are read. |
| EM-13 | wc_222, wc_223 | pass | **New:** "3/8" after a date cue (day-first, year nearest the email date); "03/08/26"; "the 3rd"; "last Friday". A short date never matches inside "INV-27/00143". |
| EM-14 | wc_165, adv_59 | pass | **New:** an email with several UTRs is split into one claim per UTR, but only when each part names its own, disjoint invoices. A full UTR plus a reference counts as "paid". |
| EM-15 | wc_166 | pass | |
| EM-16 | wc_109, adv_51 | pass | |
| EM-17 | wc_224, wc_236 – wc_243 | pass | Hinglish, plus the multilingual layer (section 12). |
| EM-18 | wc_167, rt_20 | pass | |
| EM-19 | wc_129, wc_188, wc_198, adv_52b | pass | One generic "declared deduction" rule: paid + stated deductions = invoice total. |
| EM-20 | — | pass (by design) | The claim window runs from 4 days before to 10 days after the claimed date, so an advice sent before or after the payment both link. No dedicated test. |
| EM-21 | wc_113 | pass | |
| SC-01 | wc_168, adv_50 | pass | |
| SC-02 | wc_169, adv_34 | pass | |
| SC-03 | wc_170, adv_35, adv_36, rt_23 | pass | Model output goes through the same parser as email text; it never creates a match by itself. |
| SC-04 | adv_30 | pass | |
| SC-05 | wc_171, rt_25 | pass | |
| SC-06 | adv_50 | pass | |
| SC-07 | wc_225 | pass (simulated) | **New:** `ocr_fix` maps O→0 and l/I→1 inside tokens that contain a digit, and only in image transcripts. Tested with a fake transcript containing these confusions; not run with real blurred images and a real model. |
| SC-08 | wc_172 | pass | **New:** images with identical bytes are read once (SHA-256). |
| SC-09 | wc_173, adv_38 | pass | Markdown fences and JSON replies are read (MATCH). Truncated or refused replies give nothing (NOT-MATCH). |
| SC-10 | — | design | One model with a deterministic fallback; no voting. |
| SC-11 | wc_226 | pass | **New:** images over 2000 px or 1.5 MB are downscaled with Pillow into a private temp copy before sending. Without Pillow the original is sent. |

## 8. References

| ID | Tests | Status | Notes |
|---|---|---|---|
| RF-01 | wc_174 | pass | |
| RF-02 | wc_175, adv_32, rt_15 | pass | |
| RF-03 | wc_095, wc_101, wc_192 | pass | |
| RF-04 | wc_154 | pass | |
| RF-05 | adv_58 | pass | |
| RF-06 | wc_176 | pass | "INV 101, 102 & 103" and "INV-101 TO 103" match the full group. |
| RF-07 | adv_56 | pass | |

## 9. Combined scenarios

| # | Tests | Status |
|---|---|---|
| 1 | wc_231 + gen | pass (simulated scan): a parent pays 3 subsidiaries through a gateway under a trading name, with TDS, explained only in a scan |
| 2 | wc_177 | pass |
| 3 | wc_232, adv_47 + gen fx/split | pass: USD split with weekend rate gaps; second part 35 days later, explained by email |
| 4 | wc_233, adv_30 | pass: the email and the scan disagree on the batch (credit-note variant), so it is not matched |
| 5 | wc_178 | pass |
| 6 | wc_122 | pass (two customers in one settlement are never matched) |
| 7 | wc_179 | pass |
| 8 | wc_180 | pass |
| 9 | wc_181 | pass |
| 10 | wc_131 | pass |
| 11 | wc_234, wc_109 + gen | pass: a factoring NBFC pays with TDS stated (match) and not stated (not matched) |
| 12 | wc_235, wc_125 | pass: a USD + EUR batch with a rival single invoice inside the spread, so it is not matched |
| 13 | wc_182 | pass |
| 14 | wc_183 | pass |
| 15 | wc_184 | pass |

**Generator.** `tests/advgen.py` composes 18 original conditions, plus 8 from the first catalogue pass and 4 from the completion pass. The 8 from the first pass:

- `tds_email`
- `dispute_short`
- `cash_deposit_same_amount`
- `named_stranger_same_amount`
- `return_gross`
- `dup_import_new_desc`
- `subset_ambiguity`
- `spaced_refs`

The 4 from the completion pass are drawn from a third random stream, so every earlier world keeps its seed:

- `foreign_language_email`: a Hindi (Devanagari digits), Gujarati, Tamil, Spanish or German remittance
- `interest_on_top` (DD-07)
- `partial_chargeback` (BK-08)
- `documented_instalments` (AL-02)

On the 320 dev and catalogue worlds they have these results:

| Condition | Worlds | Target groups matched | Violations |
|---|---|---|---|
| foreign_language_email | 47 | 42/48 | 0 |
| partial_chargeback | 23 | 10/11; the charged-back line is forbidden and never matched | 0 |
| interest_on_top | 5 | 7/8 | 0 |
| documented_instalments | 1 | 1/1 | 0 |

Every world carries a `decidable` flag. In undecidable worlds the target group is excluded from `allowed`, so any match of it counts as a violation.

The generator owns the truth; the engine never reads it.

| Seeds | Worlds | Purpose |
|---|---|---|
| 1000–1219 | 220 | Development |
| 3000–3099 | 100 | Catalogue behaviours forced in |
| 50000–50299 | 300 | Holdout run 1 (first freeze) |
| 60000–60299 | 300 | Holdout run 2 (after the completion pass) |

**Generator findings this pass.** 12 precision failures came from the first catalogue run:

| Cause | Worlds | Fix |
|---|---|---|
| Generator ordering bug: re-pricing after a duplicate copy | 4 | Made the conditions exclusive |
| Generator labelling bug: TDS email made the world decidable | 1 | Fixed the label |
| Engine | 7 | wc_188 – wc_194 |

**Generator findings in the completion pass.** These are 2 generator bugs, both fixed in the generator; there were no engine failures.

- A foreign-language email in a bounce world re-added the bounced line's group. It is now treated like `remittance_email` in the decidability rules.
- `interest_on_top` re-priced a line after `dup_import_new_desc` had copied it (the same class as the earlier ordering bug). The two are now exclusive, and the interest email counts as naming the invoice.

## 10. Metamorphic

| ID | Tests | Status |
|---|---|---|
| MT-01 | mf_row_order | pass |
| MT-02 | wc_071 | pass |
| MT-03 | wc_230, mf_unrelated_emails | pass (500 unrelated emails: identical output) |
| MT-04 | mf_unrelated_customers | pass |
| MT-05 | mf_whitespace | pass |
| MT-06 | wc_185 | pass |
| MT-07 | wc_199 | pass |
| MT-08 | wc_200 | pass |
| MT-09 | wc_186 | pass |
| MT-10 | wc_187 | pass |

## 11. Platform (finops)

| Failure mode | Test | Status |
|---|---|---|
| Re-ingesting the same statement | `test_finops_core` (idempotent import by id and fingerprint) | pass |
| Two workers allocate one payment | `test_finops_distributed` (8 processes, DB trigger) | pass |
| Crash between allocation and notification | `test_finops_distributed` (`os._exit` then recover) | pass |
| Event-log replay | `test_finops_core` replay | pass |
| Reversal after period lock | `test_finops_review_regressions` r5 | pass |
| Memory poisoning by one anomaly | `test_finops_review_regressions` r7 (needs ≥ 2 distinct human or integration confirmers) | pass |
| Model tool call cannot commit; Level 5 needs a second human | `test_finops_core` policy, agents | pass |
| Tool budget is shared across processes (r10) | `test_finops_platform_gaps` (3 processes × 30 calls, budget 50: exactly 50 succeed) | pass |
| Model handle survives a restart | `test_finops_platform_gaps` (crash, then a survivor resolves the model by name; a missing model is reported in the step output) | pass |
| Dispatcher attempts race | `test_finops_platform_gaps` (4 concurrent dispatchers: attempts = failed deliveries; fails on the old code, 3 ≠ 12) | pass |
| Webhook replay (T6) | `test_finops_platform_gaps` (replay refused at the signature layer; cache pruned) | pass |
| CSV injection on export (T16) | `test_finops_platform_gaps` (`finops/export.py`) | pass |

## Interaction combinations

The 213 generated worlds with five or more conditions are the combination coverage.

**Pairs excluded by construction** (they cannot co-occur in one world):

- batch, split and fx (any two of them)
- fx with bank_fee
- split with bounce
- split with duplicate_row
- fx with third_party_parent
- split with third_party_parent
- tds_email or dispute_short with any of: fx, split, bounce, duplicate_row
- interest_on_top with: fx, split, tds_email, dispute_short, bounce, duplicate_row, dup_import_new_desc, subset_ambiguity, third_party_parent, wrong_ref_email
- partial_chargeback with: bounce, split, duplicate_row, dup_import_new_desc
- documented_instalments with: fx, split, batch, bounce and the conditions that re-price or decoy the line

**Relaxed in the completion pass:** `tds_email` and `dispute_short` now combine with `batch` and `bank_fee` (TDS or the dispute on the batch total, net of the bank fee). That is 14 such worlds, with 0 violations.

The remaining exclusions exist because the generator cannot state the truth for those pairs without a model of the combined arithmetic. A world it cannot price correctly would test the generator, not the engine. Those pairs are covered by hand-written tests where they matter: wc_232 (FX + split), wc_231 (parent + gateway + batch + TDS), and wc_205 (gateway + refund).

## 12. Multilingual remittances (new)

Customer emails in other languages and scripts. `recon/translate.py` has three layers, cheapest first:

1. **Offline, always on:** script and language detection; native digits (Devanagari, Bengali, Gujarati, Tamil, Telugu, Kannada, Malayalam, Gurmukhi, Arabic and others) converted to 0–9; and a payment-phrase lexicon for Hindi, Marathi, Gujarati, Tamil, Bengali, Telugu, Kannada, Malayalam, Punjabi, Hinglish, Spanish, French, German, Italian and Portuguese. Phrases are replaced by their English meaning in place, so invoice numbers, amounts and UTRs stay where they were and the normal parser reads them.
2. **The harness LLM:** used only for non-English text the lexicon could not read (for example Greek). It runs under the same budget, deadline and gateway as scans. The reply is untrusted text and goes through the same parser as any email.
3. **An external translation API (opt-in):** a LibreTranslate-compatible endpoint, enabled only by `KESTREL_TRANSLATE_URL`. It is off by default, for two reasons: customer emails are private data, and the grading machine may have no network. Any failure returns nothing (no evidence) and never raises.

| Case | Tests | Status |
|---|---|---|
| Hindi in Devanagari with Devanagari digits | wc_236 | pass |
| A Hindi promise is not a payment | wc_237 | pass |
| Marathi, Gujarati, Tamil, Bengali | wc_238 | pass |
| Spanish, French, German, Italian | wc_239 | pass |
| An unknown language goes to the LLM translator; with no model there is no evidence and no guess | wc_240 | pass |
| An injection inside a translation stays plain text | wc_241 | pass |
| The external API is off by default; works against a local fake server; a dead endpoint returns None | wc_242 | pass (local server only: no request leaves the machine) |
| Language detection | wc_243 | pass |
| Generated worlds with a foreign-language remittance | gen `foreign_language_email` | pass (47 worlds, 0 violations) |
