# Platform roadmap

Ordered by what reduces financial risk soonest. Each step has an exit criterion that can be measured.

**This is not production-ready.** Unit, generated, chaos and concurrency tests pass on SQLite in one process family. The items in Phase 1 are preconditions for any production claim.

## Phase 0: done in this repo

Also done: the webhook replay cache (T6), domain-alias poisoning mitigation (T4), CSV export escaping (T16), a tool budget shared across processes, and a model handle that survives restarts.

**Engine**

- `solve()` interface unchanged.
- The run never crashes; each stage is isolated.
- Thresholds are taken from the price sheet.
- 180 worst-case tests, 63 adversarial tests, 30 red-team tests and 320 generated worlds; results are in `TEST_RESULTS.md`.
- Multilingual remittances: an offline lexicon for 15 languages and scripts, LLM translation as a fallback, and an opt-in external API.
- Many-to-many and instalment groups, partial chargebacks, gateway clawbacks, interest on top, and FX-currency deductions (formerly Phase 3).

**Platform (`finops/`)**

- **Data model:** integer-minor-unit money, an event envelope with upcasters, an append-only ledger whose invariants are DB triggers, and a hash-chained audit log.
- **Messaging:** outbox, inbox and DLQ.
- **Workflows:** durable, with leases, fencing tokens and a heartbeat.
- **Control:** a policy engine with levels 0–5, evidence tiers, and memory that needs two confirmers.
- **Model access:** a gateway with breakers and a shared budget.
- **Connectors:** camt.053, a signed webhook, and kit CSV.
- **Agent surface:** typed and scoped agent tools, with no commit tool.

## Phase 1: preconditions for a pilot (one tenant, shadow mode)

| Item | Exit criterion |
|---|---|
| PostgreSQL port of `store.py` (triggers → constraints and `SELECT … FOR UPDATE`) | Every `test_finops_*` test passes against PostgreSQL, including the 8-process race |
| Backups with a tested restore | Restore to a new instance; `verify_audit_chain()` and `check_invariants()` are clean |
| Secrets in a vault; key rotation | No secret in env files or the repo; rotation drill done |
| **Shadow mode:** the platform proposes, humans post | 4 weeks; precision of proposals ≥ 99.5 % on human-checked samples; 0 invariant violations |
| CI: lint, all suites, dependency and secrets scan | Required on every merge |

## Phase 2: bounded autonomy

| Item | Exit criterion |
|---|---|
| Level 3 (auto-commit) for exact or fee matches below an amount limit, per tenant | Precision measured in shadow mode ≥ the break-even for that tenant's cost of error |
| Exception workbench UI on `ExceptionService` | Median time to resolve a case is measured; every resolution is audited |
| Real bank feeds (one ISO 20022 bank and one gateway settlement API) behind the connector interface | Against a bank sandbox, not a mock: coverage-gap and duplicate detection checked |
| Jurisdiction module for India (TDS sections, GST-TDS, rounding) under ADR-011 | Policy tests per section; a tax advisor reviews the rules (not done by engineering) |
| Learning loop: verified memory feeds alias suggestions **to humans**, never straight into the engine | Suggestions accepted by humans ≥ 80 % |

## Phase 3: scale and more autonomy

| Item | Exit criterion |
|---|---|
| Document intelligence as a separate service (ADR-001) | Process isolation; image sandboxing; per-tenant model budgets |
| Gateway settlement reports as an input (chargebacks and refunds are itemised, not inferred) | The suspect flags from BK-08/BK-10 are replaced by exact netting |
| Level 4 (auto-adjust: write-offs below a threshold), with a second human approver for anything above it | Policy and audit tests; a finance owner signs off |
| Level 5 (refunds and transfers) | **Not planned.** It would need a separate threat model, dual control and a bank-side limit. |

## Not doing (and why)

- **Microservices now:** correctness needs one transaction across payment, invoice and allocation (ADR-001).
- **LLM agents in the financial path:** deterministic code does the work reliably. Models read documents only (ADR-007).
- **Exactly-once messaging:** idempotency at every consumer instead (ADR-004).
