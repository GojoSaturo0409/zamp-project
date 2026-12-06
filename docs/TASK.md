# Kestrel Supplies: match customer payments to invoices

## The problem
Kestrel Supplies (fictional) is a B2B distributor. It sends invoices to its customers, and
their payments arrive in its bank account. Finance has to work out which invoices each
payment settles.

Build a program that does this. For every bank line, it decides whether the line settles
invoices and which ones. When it is not sure, it can send its best guess to a person for
review or leave the line unmatched.

## Example
Invoice `I9001` to Meghna Textiles is for ₹1,23,900, due on 20 July. The bank statement has:

```
txn_id  date        description                    amount_inr
B9001   2026-07-23  RTGS MEGHNA TEXTILES 228642    123880.00
```

The name matches, the payment is three days after the due date, and the ₹20 gap is a bank
fee. So `B9001` settles `I9001`:

```json
{"bank_ids": ["B9001"], "invoice_ids": ["I9001"]}
```

## What you build
`solve.py` defines `solve(data_dir, prices, llm) -> dict` and returns two lists of groups:

```json
{"matches":      [{"bank_ids": ["B0012"], "invoice_ids": ["I0040", "I0041"]}],
 "needs_review": [{"bank_ids": ["B0101", "B0107"], "invoice_ids": ["I0007"]}]}
```

- A group is one or more bank lines settling one or more invoices.
- `matches` are groups you are confident about; `needs_review` are groups you want a person to check.
- A bank line or invoice may appear in at most one group. Anything you leave out counts as
  unmatched.
- `llm` is the only way to call a language model (see Limits). `prices` is the price sheet
  you are scored with (see Scoring).

## The data (`data/`)
| File | Contents |
|---|---|
| `invoices.csv` | invoice_id, customer_id, invoice_no, po_number (the customer's PO), description, amount, currency (INR/USD/EUR), invoice_date, due_date |
| `customers.csv` | customer_id, legal_name, known_aliases (incomplete), notes (contract notes, may be empty) |
| `bank.csv` | txn_id, date, description (free text from the bank), amount_inr (credits positive, debits negative) |
| `fx_rates.csv` | date, currency, inr_per_unit |
| `remittances/*.txt` | Emails from customers, written by people. Some describe payments (by invoice number, PO, or what was bought); some promise payments that may never arrive; some are unrelated |
| `remittances/*.jpg` | Attachments. Some emails only say "advice attached"; the details are in a scanned or photographed payment advice. The email's `Attachment:` header names its file |

`answers_dev.json` has the correct groups for dev, so you can check your work.

## How payments behave
- **Payment window:** customers usually pay between 3 days before and 15 days after the due
  date. Later payments usually carry a reference or are explained in an email.
- **Bank fees:** a bank transfer may arrive up to INR 50 short.
- **Gateways:** payments made through a payment gateway (PayU, Razorpay, CCAvenue,
  Cashfree) arrive up to 2.5% short. The bank description shows the gateway and usually
  the customer's trading name, not its legal name.
- **Foreign currency:** USD/EUR invoices are converted at the rate for the payment date
  (±1 day), and the bank keeps a spread of up to 0.5%.
- **Split payments:** one invoice may be paid in two bank lines within 30 days.
- **Batch payments:** one bank line may pay several invoices (usually 2–4) from the same customer.
- **Not everything matches:** some bank lines are not customer payments, some invoices
  are unpaid, and some payments bounce (a later debit line reverses them). A bounced
  payment does not settle anything.
- **Bank descriptions** vary: full name and invoice number, a shortened name, a gateway
  and trading name, or only a reference number.

## Scoring (`prices`)
Your score is the net amount in rupees: every correct match saves money, every wrong match
costs much more, and every LLM call costs money.

| Outcome | Default |
|---|---|
| Correct match | +500 |
| Wrong match (group not exactly right) | −2,000 |
| Each `needs_review` group | −100, plus +300 if the group was exactly right |
| LLM spend | −(USD spent × 85) × `llm_inr_multiplier` (default 100) |

**We score your submission on hidden data under three different price sheets** within these
ranges, so read `prices` instead of hard-coding them:
`wrong_match` −1,000 to −5,000 · `review` −50 to −300 · `llm_inr_multiplier` 30 to 300.

## Dev and hidden data
- **`data/`** (dev) is small and comes with answers. Use it to build and check your solution.
- **The hidden data is not a copy of dev.** It covers a later period, is **about 19× larger**
  (roughly 2,400 bank lines, 2,500 invoices and 1,500 emails, about 250 of them with scans)
  under the **same 5-minute limit**, has different customers, and includes payment behaviours
  that do not appear in dev at all. As in real life, customers usually explain anything
  unusual in their emails.

## Build an engine, not a lookup table
We run your `solve.py` on data it has never seen: different customers, different invoices,
a later period. Rules keyed to specific dev IDs, names or amounts will not carry over. Build
something general that a finance team could keep extending as new payment patterns turn up,
and think beyond the examples dev happens to show you.

## Limits
- 5 minutes per run on 2 CPUs. Python 3.11, standard library plus your `requirements.txt`.
  A run that exceeds the time limit scores 0.
- LLM calls go only through `llm.complete(...)`, with one of these models (all read images via
  `images=[path]`):
  - `anthropic/claude-haiku-5.5`
  - `openai/gpt-6-luna`
  - `z-ai/glm-5.3-flash`
- LLM spend is capped at $0.50 per run.
- Do not change `run.py` or `llm.py`.

## Your LLM budget: $2.50 in total
Your key has **$2.50 for the whole assignment**; when it runs out, your LLM calls fail.
`run.py` caches every LLM reply in `.llm_cache.jsonl`, so re-running with unchanged prompts
is free. `billed_usd` is what a run actually cost you; `spent_usd` is what the scorer charges
(cached calls included, exactly as on hidden, where nothing is cached). Delete the file or
pass `--no-cache` to start fresh. We pay for the hidden runs.

## Run
```bash
export OPENROUTER_API_KEY=...      # your key
python run.py                      # score solve.py on dev
python run.py --misses             # list every wrong and missed group
```

## What to submit
One zip, built with `pack.py` (hand-made zips are not accepted). Put `decisions.md` and
`transcripts/` in the kit folder, next to `solve.py`; `pack.py` builds the zip from them and your code:

```
submission_<your-name>.zip
├── decisions.md      # your top 5 decisions (see below)
├── transcripts/      # every AI-agent session you used on this assignment
└── solution/         # your code: solve.py, any modules, requirements.txt
```

**`decisions.md`**: the 5 most important decisions **you** made while building this. Write it
yourself, in your own words, not generated by an AI tool. For each one: what you chose, why,
and what you considered and rejected. A few lines per decision, under 600 words in total.
Start from `decisions_template.md`.

**`transcripts/`**: export every AI-agent session you used on this assignment, complete and
unedited. Chat share links are not accepted; submit files.

| Tool | How to export |
|---|---|
| Claude Code | Sessions are saved as `.jsonl` under `~/.claude/projects/`, one folder per working directory (its path with `/` replaced by `-`). Copy that whole folder: `cp -r ~/.claude/projects/<folder> transcripts/claude-code` |
| Codex CLI | Sessions are saved as `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`. Copy the files from the days you worked on this into `transcripts/codex/` |
| Cursor | In the Agent panel, open each conversation, then `...` → Export Chat (Markdown). Save the `.md` files into `transcripts/cursor/` |
| Antigravity | Export each conversation from the agent panel to Markdown and save it into `transcripts/antigravity/`. If export does not work in your version, use the standard format below |
| Anything else | Convert each session to the standard format below |

Standard format: one `.jsonl` file per session, one JSON object per message, in order:
```json
{"ts": "2026-11-20T10:31:02Z", "role": "user", "content": "Why are 40 payments unmatched?", "tool": null}
{"ts": "2026-11-20T10:31:09Z", "role": "assistant", "content": "Most are ...", "tool": null}
{"ts": "2026-11-20T10:31:15Z", "role": "tool", "content": "...command output...", "tool": "bash"}
```
`role` is `user`, `assistant` or `tool`; `tool` names the tool for tool messages, else `null`.

Transcripts can contain API keys from your shell history. `pack.py` replaces anything that
looks like a key with `[REDACTED]` in the zip (your files are not changed), but check them yourself too.

**`solution/`**: `pack.py` copies your code from the kit folder and leaves out the data,
`run.py`, `llm.py`, caches, virtualenvs and `.env` files.

```bash
python pack.py --name "Your Name"          # checks everything, then writes submission_your-name.zip
python pack.py --name "Your Name" --smoke  # also runs your solution on dev first
```

## How we judge
- Your score on the hidden data, under the three price sheets.
- Code quality.
- `decisions.md`: how extensible and platform-like your solution is, not only whether the core cases work.
