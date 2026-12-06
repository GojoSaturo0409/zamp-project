# Kestrel Supplies: payment reconciliation engine

Matches customer bank payments to open invoices for a fictional B2B distributor. For every
bank line it decides whether the line settles invoices and which ones. Confident groups are
returned as `matches`; uncertain ones go to `needs_review`; everything else stays unmatched.

The engine handles bank-fee shortfalls, payment-gateway deductions, USD/EUR invoices, split
and batch payments, bounced payments, and customer remittance emails (including scanned
payment advices, read with an LLM). A decision policy picks match, review or skip by
expected value under the live price sheet instead of fixed thresholds.

On the dev set: 94 correct groups, score ₹47,200 (89.9% of the maximum).

## Quick start

```bash
export OPENROUTER_API_KEY=...   # only needed for LLM calls; replies are cached
python run.py                   # score solve.py on the dev data
python run.py --misses          # list every wrong and missed group
```

Python 3.11+, standard library only (Pillow is optional, for downscaling large scans).

## Layout

| Path | What it is |
|---|---|
| `solve.py` | Entry point: `solve(data_dir, prices, llm)` |
| `recon/` | The reconciliation engine (parsing, identity, candidates, scoring, assignment, decision, validation) |
| `finops/` | Platform layer around the engine: ledger, events, workflow, policy, connectors, export |
| `data/` | Dev dataset: invoices, customers, bank lines, FX rates, remittance emails and scans |
| `answers_dev.json` | Ground-truth groups for the dev set |
| `tests/` | Unit, adversarial, metamorphic and generated-scenario tests |
| `tools/` | Synthetic data generator, calibration, stress, holdout and report-building scripts |
| `results/` | Measured outputs: calibration, stress runs, holdouts, freeze hashes (`results/freeze/`) |
| `docs/` | Design, architecture, threat model, failure-mode catalogue, reports (see below) |
| `transcripts/` | AI-agent session logs used while building this |
| `submission/` | Packaged submission zips |
| `run.py`, `llm.py`, `pack.py` | Assignment harness: runner, LLM client, submission packer (not modified) |
| `decisions.md` | The five key design decisions |

## Documentation

Start with [`docs/DESIGN.md`](docs/DESIGN.md), then:

- [`docs/PLATFORM_ARCHITECTURE.md`](docs/PLATFORM_ARCHITECTURE.md) and [`docs/ARCHITECTURE_DECISIONS.md`](docs/ARCHITECTURE_DECISIONS.md): structure and why
- [`docs/FAILURE_MODE_CATALOG.md`](docs/FAILURE_MODE_CATALOG.md) and [`docs/SECURITY_THREAT_MODEL.md`](docs/SECURITY_THREAT_MODEL.md): what can go wrong
- [`docs/REPORT.md`](docs/REPORT.md), [`docs/MISSION_REPORT.md`](docs/MISSION_REPORT.md), [`docs/TEST_RESULTS.md`](docs/TEST_RESULTS.md): measured results
- [`docs/PLATFORM_ROADMAP.md`](docs/PLATFORM_ROADMAP.md): what comes next
- [`docs/TASK.md`](docs/TASK.md): the original assignment brief

## Tests

```bash
python -m unittest discover -s tests
```

## Packaging

```bash
python pack.py --name "Your Name" [--smoke]   # writes submission_<name>.zip
```
