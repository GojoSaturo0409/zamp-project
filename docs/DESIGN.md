# Kestrel reconciliation engine: design

Status: design, before implementation. Based on the dev data in `data/`, `README.md`, `run.py` and `llm.py`.

---

## 0. The design in one paragraph

A deterministic **evidence pipeline** in plain Python. Each bank credit is classified. Each email or scan becomes a typed **Claim**. Every source points at a **customer** through one identity index. Pluggable **settlement rules** then propose candidate groups (bank lines ⇄ invoices), each carrying the evidence that supports it. A scorer turns that evidence into an estimated probability *p* that the group is exactly right. A global assigner picks non-conflicting groups. An expected-value policy built from `prices` sends each group to `matches`, `needs_review` or nothing. The LLM does one job: turning unstructured documents (scans, and emails regex can't parse) into the same Claim schema. It never does arithmetic and never decides a match.

---

## 1. What the dev data actually shows (and why it matters)

These came from reading all 131 bank lines, 159 invoices, 68 emails, a scan and the answer key. Each one drives a design decision.

| Finding | Example | Design consequence |
|---|---|---|
| 105 truth groups: 91 are 1:1, 12 are batches (1:2 to 1:4), 2 are splits (2:1) | B0101 → 4 Coastal invoices | Candidate generation must produce 1:N and N:1, not just 1:1 |
| Bank descriptions come in 5 shapes (`desc_a`–`desc_e`) | `NEFT CR SAFFRON ... BILL 0510 0511 0512`; `RTGS KAVERIPHAR 114665`; `RZP/.../QUICKKART`; `BY CLG 23480722`; `IMPS/642523184551/00072392` | A parser per shape; `desc_e` carries the **tail of the PO number** (PO 4500072392) |
| Names get truncated and squashed | `KAVERI PHARM`, `KAVERIPHAR`, `LOTUSTEXT`, `ORION CHEMI` | Match on prefixes of the space-free name, not fuzzy similarity |
| First words are shared across customers | Zenith ×3, Kaveri ×2, Crestline ×2, Narmada ×2, Bluefin ×2, Coastal ×2, Northwind ×2 … | The identity index must report **ambiguity**, never best-guess |
| Gateway payers appear only under trading names, which live in `notes` | C009 "trades as 'QuickKart'" → `RZP/…/QUICKKART` | Parse `notes` for trading names and gateway flags; email signatures too ("FarmDirect (a unit of Harbor Logistics…)") |
| Reversals come in several forms | `RETURN NEFT 642523545961` (full ref), `NEFT RTN 058837` (ref tail), `RTGS RETURN 24656808`, `NEFT RTN 119917` (amount only) | Pair a debit with an earlier credit by exact amount within N days; a matching reference raises confidence. **Both** lines drop out |
| 24 credits are not customer payments | `INT CREDIT`, `GST REFUND CBIC`, `INSURANCE CLAIM SETTL`, `REFUND FROM…`, `TRF FROM SNEHA RAO`, `IMPS NEHA … PERSONAL` | A non-customer classifier. Trap: email senders are also called Sneha/Neha/Anita, so **a person's first name is never identity evidence** |
| Emails cite the wrong invoice number | msg_0035 (Jupiter) cites KS/26-27/0414 (Deccan's invoice) for ₹2,63,783.10, which is exactly Jupiter's own 0415; msg_0001 (Jupiter) cites 0483 (Crestline's) | A cited reference is one piece of evidence, checked against sender identity and amount. A reference to another customer's invoice counts *against* that link |
| Emails use many reference forms | `KS/26-27/0442`, `KS-0412`, `#538`, `inv 539`, `bill no. 432`, PO numbers, "July pallet hire invoice for Kolkata" | Normalise everything to the invoice serial; a description matcher handles the "what was bought" style |
| Amounts can be stated in lakh | "₹0.52 lakh" | A lakh amount carries a tolerance of ±₹500 (0.005 lakh) |
| Dates can be relative | "yesterday", "on Friday", "on Sunday", "today" | Resolve against the email's `Date:` header |
| Promises are not payments | "has been approved and will be released in the coming days" (msg_0058, and that payment later bounced) | Claim status `promised`. It can corroborate a later credit but never creates a match alone |
| Explained short payments exist | msg_0065: "taken the 2% early-payment discount … invoice total Rs.3,35,476.36" | **General rule**: if an email states the exact amount paid against named invoices, that amount replaces the tolerance rules. This is how unseen behaviours (TDS, credit notes, deductions) will mostly show up |
| Split payments are announced | msg_0016: "part 1 of 2, with the balance to follow"; msg_0013: "final part, invoice now fully settled" | Split detection relies on claims plus the rule "same customer, within 30 days, sum ≈ invoice" |
| Retainer customers have identical invoices every fortnight | C029: ₹88,500 × 6 | Same-amount ambiguity: break ties by closeness to the due date, oldest first, and lower *p* |
| Scans are clean, typed advices | msg_0017: three references in three formats, a total and a value date | A cheap vision model reads these reliably; check its output against the ledger |
| 6 of 16 UTRs quoted in emails appear in bank descriptions | UTR 642527574356 ↔ B0099 | An exact UTR match is the strongest bank↔claim link; a missing UTR is not negative evidence |
| Junk emails | address changes, discount enquiries, statement requests, item tables in USD dated 2024 | A claim needs a payment intent plus an amount or reference, or it is dropped |

**Scale check for hidden data:** 2,400 bank lines, 2,500 invoices, 1,500 emails, 250 scans, a 5-minute limit and 2 CPUs. Python matching is cheap if candidates are grouped by customer. The **LLM latency** is the real constraint: 250 scans at about 3 s each, run one after another, is 750 s. LLM calls **must run concurrently** (I/O-bound, so a thread pool works on 2 CPUs) under a hard time limit.

---

## 2. Where this design differs from the pasted plan

The pasted plan is a good catalogue of risks. I'm keeping the ideas and dropping the machinery:

- **No multi-agent framework, no runtime "skill" `.md` files.** Loading prose into prompts costs tokens and hides logic from code review. The "agents" become ordinary modules with narrow interfaces. Domain policy lives in code and config (`config.py`), where it is testable.
- **"Hooks" become validators** (Specification pattern, §5). They are not a separate event system.
- **Don't build for what the schema can't express.** There is no credit-note file, cancellation flag or payment-status field. Behaviours like TDS, credit notes, overpayment and third-party payers will reach us **through emails**, so the general claim-driven path (§4.5) is the investment, not ten special cases.
- **Probability, not "confidence scores".** Decisions use expected value with the live price sheet, and *p* is calibrated on dev (§4.8).

---

## 3. Architecture

```
                         solve(data_dir, prices, llm)
                                     │
                         ┌───────────▼───────────┐
                         │  Pipeline (stages)    │  ← each stage reads/writes a shared Context
                         └───────────┬───────────┘
 1 Load & normalise   → Ledger (invoices, customers, bank, fx) as typed records, money in paise
 2 Classify bank      → BankLine.kind ∈ {customer, non_customer, reversed, reversal}, gateway, refs
 3 Resolve identity   → IdentityIndex: text → {customer_ids} (+ ambiguity)
 4 Extract claims     → Claim per email/scan  (regex chain → LLM fallback, validated, cached)
 5 Link claims        → Claim ↔ BankLine links (UTR, customer+amount+date)
 6 Generate candidates→ CandidateGroup[] from SettlementRules (1:1, fee, gateway, FX, batch, split, claim-declared)
 7 Score              → p(group exactly right) from evidence features + ambiguity margin
 8 Assign             → non-overlapping set (exact search per customer component, greedy fallback)
 9 Decide             → match / review / drop by expected value under `prices`
10 Validate & emit    → invariants; {"matches": [...], "needs_review": [...]}
```

### Module layout (inside the kit folder, so `pack.py` ships it as `solution/`)

```
solve.py                    # thin entry point: builds and runs the pipeline
recon/
  config.py                 # tolerances, windows, regexes, keyword lists: data, not code
  money.py                  # Money (int paise), Indian-format/lakh parsing, tolerance helpers
  model.py                  # dataclasses: Invoice, Customer, BankLine, Claim, Evidence, CandidateGroup, Decision
  ledger.py                 # Repository: loads CSVs, indexes by customer / serial / PO / date
  pipeline.py               # Pipeline + Stage base class + Context
  bank/
    classifier.py           # non-customer, gateway, rail (NEFT/RTGS/IMPS/UPI/CLG/SWIFT)
    description.py          # chain of description parsers → refs, name fragment, invoice serials, PO tail
    reversals.py            # debit↔credit pairing
  identity/
    index.py                # alias index: legal, known_aliases, trading names from notes, email domains/signatures
  remittance/
    extractors.py           # Chain: RegexExtractor → LLMTextExtractor ; ImageExtractor
    claim_validator.py      # drops refs that don't exist, flags cross-customer refs, resolves relative dates
    llm_gateway.py          # Proxy: cache, budget guard, deadline, thread pool, JSON repair
    prompts.py              # versioned prompt templates
  matching/
    rules.py                # SettlementRule strategies + registry
    fx.py                   # expected INR range for a foreign invoice on a date
    combos.py               # bounded subset-sum (batch), pair search (split)
    scorer.py               # features → p (calibrated)
    assigner.py             # conflict resolution
  decision.py               # EV policy from prices
  validate.py               # output invariants (Specification objects)
tools/
  synth.py                  # synthetic dataset generator with ground truth (dev-only, not called by solve)
  sweep.py                  # run.py across several price sheets and synthetic seeds
tests/                      # unit tests per rule/parser
```

---

## 4. Components in detail

### 4.1 Load & normalise (`ledger.py`, `money.py`)
- Money is **integer paise** everywhere (`Money` value object). Floats appear only at the CSV boundary.
- Parse `1,45,768.94`, `Rs.`, `INR`, `₹`, `$`, and `0.52 lakh` / `1.15 lakh` / `crore`. A parsed amount records its **precision** (exact versus lakh-rounded), and matching uses that precision.
- Invoice serial = the trailing digits of `invoice_no` (`KS/26-27/0412` → `412`). Index invoices by serial, by PO (full and last 5–8 digits), and by customer.
- FX: a `(currency, date) → rate` map with a ±1-day lookup that returns **every** rate in the window, never just the nearest.

### 4.2 Classify bank lines (`bank/`)
1. **Description parsers** form a chain. Each one recognises a shape and returns `ParsedDescription(rail, utr, name_fragment, invoice_serials, po_tail, gateway)`. The shapes come from dev: `NEFT CR <NAME> BILL nnnn…`, `IMPS-<utr>-<NAME>-KS/..`, `RTGS <NAME> <n>`, `<GW>/<utr>/<TRADENAME>`, `BY CLG n`, `UPI/<utr>`, `IMPS/<utr>/<po tail>`, `NEFT INWARD <utr>`. A final generic parser picks up any leftover tokens, so a new bank format degrades gracefully instead of failing.
2. **Non-customer classifier**: keyword list in config (`INT CREDIT`, `REFUND`, `GST`, `INSURANCE`, `DEPOSIT RETURN`, `TRF FROM <person>`, `PERSONAL`, `SALARY`, …), plus a fallback: no customer identity, no claim link and no reference means the line is never auto-matched.
3. **Reversals**: for each debit, find earlier credits within 15 days with an **equal absolute amount**. Score each pair by reference overlap (full UTR, tail digits, or the RTGS ref embedded in the return text). If exactly one candidate exists or one clearly wins, mark both lines `reversed`/`reversal`. A bounce followed by a retry works naturally, because the retry is a separate, unpaired credit.
4. **Duplicates**: the same date, amount and description appearing twice is flagged. The second line is excluded from auto-match.

### 4.3 Identity (`identity/index.py`)
- Build keys from: the legal name with suffixes removed (`PVT LTD`, `PRIVATE LIMITED`, `LLP`, `LLC`, `SAS`, `CORP`, `LTD`), `known_aliases`, trading names parsed from `notes` (`trades as '…'`), email domains (`@kaveri.example`), and **email signatures** (`FarmDirect (a unit of Harbor Logistics…)` teaches an alias at runtime).
- Lookup normalises to uppercase with no spaces and tries **prefix matches both ways**, with at least 6 characters: `KAVERIPHAR` is a prefix of `KAVERIPHARMA`. The result is `{customer_id: strength}`, plus `ambiguous=True` when more than one customer survives.
- An email domain shared by several customers (`kaveri.example` sends for both Kaveri Motors and Kaveri Pharma) is resolved by the signature line, and by the sender only when the history is unambiguous.
- Personal first names are **excluded** as identity keys.

### 4.4 Remittance extraction (`remittance/`)
**Claim schema** (the same output whether regex or LLM produced it):
```python
Claim(source="msg_0065.txt", customer_ids={...}, status="paid|promised|part|final|correction|none",
      amount=Money|None, amount_precision=paise, pay_date=date|None, utr=str|None,
      invoice_refs=[serial...], po_refs=[...], description_hint="pallet hire Kolkata Jul",
      deduction={"kind":"early_payment_discount","amount":...}|None, part="1/2"|None,
      extractor="regex|llm_text|llm_image", raw_confidence=float)
```
**Extractor chain** (Chain of Responsibility), stopping at the first result that is good enough:
1. `RegexExtractor`: references, amounts, UTRs, dates, intent keywords (`paid|transferred|processed|credited` versus `will be released|approved`). This covers most dev emails.
2. `LLMTextExtractor`: used **only** when the email shows payment intent but regex can't anchor it to an amount or reference, or it found contradictory amounts.
3. `ImageExtractor`: every attachment named in an `Attachment:` header goes to a vision model. Scans are cheap and carry high-value references.

**Claim validation** (no LLM): drop refs that don't exist. Flag refs that belong to **another customer**, and try a serial-neighbour correction only when the amount matches exactly (the msg_0035 case). Resolve relative dates. If a later email from the same customer says "ignore / corrected / not X but Y", mark the earlier claim superseded. Several claims with the same UTR, or the same customer and amount within 3 days, collapse into one **payment event**, so evidence is never counted as money twice.

**Prompt injection:** document text sits inside delimiters, the system prompt says it is untrusted data, the output is forced to the JSON schema, and every ID is checked against the ledger. An LLM claim can't settle anything a bank line doesn't support.

### 4.5 Linking & candidate generation (`matching/`)
**Claim ↔ bank link**, from strongest to weakest:
- the UTR appears in the description;
- the invoice serials or PO tail in the description equal the claim's refs;
- the same customer, an amount within the claim's precision, and a bank date within [claim date − 3, claim date + 7];
- the same amount and date window with an unidentified bank line (`BY CLG`, `UPI/…`). This last one is weaker and counts only if it is the only option.

**SettlementRules** (Strategy pattern + Registry). Each rule takes `(bank lines, open invoices of a customer, claims)` and yields `CandidateGroup`s with evidence:

| Rule | Shape | Tolerance / condition |
|---|---|---|
| `ExactRule` | 1:1 | amount equal |
| `BankFeeRule` | 1:1, 1:N | 0 ≤ invoice − bank ≤ ₹50 (config) |
| `GatewayRule` | 1:1, 1:N | bank line has a gateway; 0 ≤ shortfall ≤ 2.5% |
| `FxRule` | 1:1, 1:N | INR expected = amount × rate(d±1); accept [expected × (1 − 0.5%) − ₹50, expected × (1 + small ε)] |
| `BatchRule` | 1:N, N ≤ 4 (config) | bounded subset-sum over the customer's open invoices in the date window; tolerance applied **once to the total** |
| `SplitRule` | N:1, N = 2 | two credits from the same customer within 30 days whose sum fits an invoice; needs a claim or a reference link, or a strong customer identity on both lines |
| `ClaimDeclaredRule` | any | the claim names invoices **and** states the paid amount and the bank line equals it; the shortfall is accepted when the claim explains it (discount/TDS/deduction) **or** when it is within fee rules. This is the extension point for unseen behaviours |
| `ReferenceRule` | any | invoice serials or PO tail in the bank description fix the invoice set; amount checked with the rules above |

Customer-less bank lines (`BY CLG`, `UPI/…`, `NEFT INWARD`) enter candidate generation through **claim links** or through **amount-unique** search: an exact amount match to exactly one open invoice in the window across all customers.

**Pruning:** search only inside one customer's open invoices with due date in [bank date − 60 d, bank date + 3 d] (wider when a reference exists). Subset-sum uses meet-in-the-middle with a cap of 4. This stays well under a second at hidden scale.

### 4.6 Scoring (`scorer.py`)
Each group gets evidence features:
- identity strength (exact / alias / prefix / gateway trading name / none / ambiguous);
- reference agreement (UTR, serials in description, PO tail, claim refs, contradicted refs);
- amount fit (exact / within fee / gateway / FX / claim-explained / unexplained);
- date fit (inside the window / late with reference / late without);
- claim support (paid / promised / none / contradicting);
- **alternatives**: the count and best score of other feasible groups competing for the same bank line or invoices.

These map to *p* through a small **evidence-tier table** calibrated on dev, which keeps it explainable. A logistic model is an option later. The alternatives term matters most: a perfect 1:1 fit with a second equally good invoice (the retainer case, or the I1 + I2 versus I3 subset-sum tie) must lose most of its *p*.

### 4.7 Assignment (`assigner.py`)
Groups compete only within a customer, or within a claim-linked cluster, so the conflict graph splits into small components. Each component gets an **exact search**: choose disjoint groups that maximise Σ EV. A greedy-by-EV fallback takes over when a component has more than about 20 groups.

### 4.8 Decision (`decision.py`)
With `C = correct_match`, `W = |wrong_match|`, `R = |review|` and `B = review_was_right_bonus` (all read from `prices`, defaulting to `run.py`'s values):

```
EV_match  = p·C − (1−p)·W
EV_review = p·B − R
EV_skip   = 0
```
Pick the largest. With the default prices: match when p > 0.864, review when 0.333 < p < 0.864. With W = 5000 and R = 50, the cut-offs move to 0.95 and 0.17. Because the policy is computed from `prices`, it adapts to all three hidden price sheets automatically.

**Calibration:** on dev, bucket groups by evidence tier and measure the exact-correct rate. Shrink that rate toward a conservative prior, because hidden data contains behaviours dev doesn't have.

### 4.9 LLM gateway (`llm_gateway.py`)
- **Value test before spending:** a scan costs about $0.0003, which is ₹2.5 at multiplier 100 or ₹7.7 at 300. One correct match is worth ₹500, so scans are worth reading under every price sheet. Text-email LLM calls run only for unanchored payment-intent emails.
- **Model choice:** benchmark the three allowed models on the 11 dev scans plus about 10 hard emails (accuracy × cost × latency) and pick the cheapest that gets every scan right. Haiku 5.5 is the starting assumption.
- **Concurrency:** a `ThreadPoolExecutor` with 8–12 workers, a hard **deadline** (stop submitting at about 180 s), and per-call `max_tokens` around 300.
- **Budget guard:** read `llm.spent_usd`, stop at 80% of the $0.50 cap, and catch `BudgetExceeded`.
- **Cache:** an in-run memo by content hash; `run.py`'s cache handles cross-run reuse. Prompt text is fixed and versioned, so the dev cache stays valid.
- **Robustness:** use `json_mode=True`, repair or parse leniently, retry once on schema failure, and fall back to "no claim" if that fails too.

### 4.10 Validation & output (`validate.py`)
Before emitting, check that:
- every ID exists;
- no ID is used twice across matches and reviews;
- every bank line is a surviving customer credit;
- group totals reconcile under the rule that produced them;
- no group contradicts a non-superseded claim.

A group that fails is demoted (match → review → drop), never emitted invalid. `run.py` treats an invalid group as a wrong match.

---

## 5. Design patterns: where each one is used and why

Each pattern is here because it solves a specific problem in this engine. None is used for show.

| Pattern | Where | Why it's needed here |
|---|---|---|
| **Pipeline / Template Method** | `pipeline.py`: abstract `Stage.run(ctx)` and `Pipeline([...stages])` | Fixed processing order, but stages can be swapped or added (for example a new "credit note" stage) without touching the others. Each stage is testable alone |
| **Strategy** | `SettlementRule` subclasses; FX rate strategies; `p`-estimators (tier table versus logistic) | Payment behaviours vary independently; "build an engine finance can extend" maps directly to "add a strategy" |
| **Registry (plugin)** | `@register_rule`, `@register_parser`, `@register_extractor` decorators | A new behaviour is one new class in one file; the registry finds it. This is the main extensibility point for `decisions.md` |
| **Chain of Responsibility** | Bank description parsers; remittance extractors (regex → LLM text); reversal matchers | Try the cheapest or most specific handler first and fall through; new formats slot into the chain |
| **Specification** | `validate.py` and rule preconditions: `IsCustomerCredit() & NotReversed() & WithinWindow(…)` | Composable, named business invariants, which is the safe version of the plan's "hooks". The same objects drive validation and explanations |
| **Repository** | `ledger.py` | One place that knows CSV layout and indexes; the rest of the code queries by customer, serial, PO or date |
| **Value Object** | `Money` (int paise + currency + precision), `DateWindow` | Removes float bugs and keeps tolerance logic in one place |
| **Proxy / Decorator** | `LLMGateway` wraps `llm.complete` with cache, budget guard, deadline and JSON validation | Callers see a simple `extract(doc) → Claim`; all cost and safety controls live in one place |
| **Adapter** | Regex output and LLM JSON both adapt into `Claim` | Downstream code doesn't care where a claim came from, only about its `extractor` provenance (which feeds into *p*) |
| **Factory** | `build_pipeline(config, prices, llm)` | One place that wires config, rules and the gateway, which makes dev and synthetic test variants easy |
| **Policy object** | `DecisionPolicy.from_prices(prices)` | Decision logic is isolated and unit-testable against arbitrary price sheets |

Patterns **deliberately not used**: Observer/event bus (no async consumers), Visitor (no deep class hierarchy to walk), Abstract Factory, and DI containers (one `Factory` function is enough). Adding them would hurt the code-quality score.

---

## 6. Behaviours hidden data may add, and how the design absorbs them

| Likely new behaviour | Where it lands |
|---|---|
| TDS / withholding (1%, 2%, 10% short) | `ClaimDeclaredRule` when explained; otherwise a `WithholdingRule` with config percentages, review-only unless a claim supports it |
| Partial payment (invoice still open) | No group without a claim; with "part 1 of 2" claims, `SplitRule` with N up to 3 |
| Overpayment / advance | Never auto-match; review if a claim names the invoice |
| Third-party / parent payer | Identity link comes **only** from a claim ("on behalf of …"); otherwise no match |
| Corrections / superseding emails | Claim supersession in validation |
| Split + batch mixed (N:M) | `ClaimDeclaredRule` handles explicit N:M; no blind N:M search (the combinatorics and the wrong-match risk are both too high) |
| Mixed-currency batch | `FxRule` total-level tolerance sums the per-invoice INR ranges |
| New bank description formats | Generic parser fallback; UTR/amount/claim links still work |
| New gateway names | Gateway list in config, plus "`<WORD>/<digits>/<NAME>` with a known trading name" detection |

---

## 7. Testing strategy
1. **`run.py` loop** after each build step; track the per-tag table.
2. **Unit tests** per parser and rule, using real dev strings as fixtures.
3. **Price sweep** (`tools/sweep.py`): score dev under the corner price sheets (wrong −1000/−5000, review −50/−300, multiplier 30/300).
4. **Synthetic generator** (`tools/synth.py`): new customers with fresh names and deliberate shared prefixes, a later period, 19× scale, the dev behaviours **plus** injected new ones (TDS, third-party payer, corrections, mixed N:M, unknown description format) with ground truth. Use it to measure (a) the wrong-match rate on unseen behaviours, which should stay near zero, and (b) **runtime at hidden scale with simulated LLM latency**.
5. **Ablations:** turn off the LLM, or each rule, to measure what each one is worth. This is also good material for `decisions.md`.

---

## 8. Build order

| # | Step | Expected payoff |
|---|---|---|
| 1 | `money`, `ledger`, `model`, pipeline skeleton, validator, EV policy | Safe output, no invalid groups |
| 2 | Bank classifier + reversals + non-customer | Removes the worst wrong matches |
| 3 | Identity index + description parsers + `ExactRule`/`BankFeeRule`/`ReferenceRule` | Most of the 91 singles |
| 4 | `FxRule`, `GatewayRule` | fx / gateway tags |
| 5 | `BatchRule` + assigner | 12 batch groups |
| 6 | Regex claims + linking + `ClaimDeclaredRule` + `SplitRule` | `desc_d`/`desc_e`, splits, explained discounts |
| 7 | LLM gateway: scans first, then the text fallback; model benchmark | Scanned-advice groups |
| 8 | Calibrate *p*; synthetic stress and timing tests | Robustness on hidden data |

---

## 9. Submission notes
- `decisions.md` must be **written by you, in your own words** (the README says so explicitly). §2, §4.8, §5 and the ablations in §7 give you material, but write the text yourself.
- Copy this session's transcript folder into `transcripts/` at the end (`~/.claude/projects/<folder>`).
- Keep all of `recon/` in the kit folder so `pack.py` includes it; `requirements.txt` can stay empty (standard library only).
