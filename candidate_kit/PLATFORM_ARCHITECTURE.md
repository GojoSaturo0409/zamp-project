# Platform architecture: from reconciliation engine to finance-operations platform

**Status (2026-12-03).**
- **Implemented and tested:** the components marked ✅.
- **Designed only:** the ones marked 📐; the contract exists or is described, but there is no production implementation.
- **Not started:** the ones marked ⏳.

See `TEST_RESULTS.md` for evidence and `PLATFORM_ROADMAP.md` for sequencing. Nothing here is production-ready. Persistence is SQLite and there is no network service layer, no authentication provider and no deployment.

## 1. What exists and what it is for

```
                              ┌──────────────────────── finops/ (platform) ─────────────────────────┐
 kit CSV folder ─┐            │                                                                      │
 camt.053 XML  ──┼─ Connectors ─► LedgerService ──► Store (SQLite/WAL, triggers = invariants)        │
 signed webhook ─┘  (canonical    (payments,        events + outbox │ allocations │ audit hash chain │
                     payment)      invoices,              │                                          │
                                   allocations,           ▼                                          │
                                   reversals)       Dispatcher ──► idempotent consumers (inbox), DLQ │
                                        ▲                                                            │
  Workflow engine (leases, fencing, checkpoints) ── ReconcileFolder: ingest → reconcile → notify    │
                                        │                                                            │
                     ReconciliationService ── export open state ──► recon/ engine (unchanged API)   │
                                        │    ◄── groups + probabilities + evidence                   │
                                        ├── plan exact money movement (waterfall, FX, adjustments)   │
                                        ├── PolicyEngine (deterministic, autonomy levels) ─ allow ──► commit
                                        └── needs approval / ambiguous ──► ExceptionService ──► human
                                                                             ▲        │ resolution
                     Agents (typed tools only, propose-only) ── Skills ──────┘        ▼
                     ModelGateway (routes, fallback, breakers, shared budget)   MemoryService (verified facts)
                                                                                     │ verified aliases
                                                                                     └──► next engine run
                              └──────────────────────────────────────────────────────────────────────┘
 solve.py ─────────────────────────────────────────────────────────► recon/ (assignment entry, unchanged)
```

`recon/` remains a pure function, `data_dir → groups`. It still powers `solve.py` with the same signature and behaviour. The platform treats it as the core of the Reconciliation bounded context, behind a port (`ReconciliationService.export` → `build_and_run`).

## 2. Bounded contexts: assessment

Each proposed context was judged on four tests: does it own data, does it have a distinct change cadence, does it have distinct scaling or isolation needs, and does it have a distinct trust level.

| Context | Owns | Verdict | Where now |
|---|---|---|---|
| Ingestion | raw feeds, watermarks, coverage | **Module** (later a worker pool) | ✅ `connectors/` |
| Document Intelligence | documents, extractions, provenance | **Module**. It is the first candidate for a separate *worker* (untrusted input, CPU/LLM-heavy, sandboxing) | ✅ regex+LLM in `recon/claims.py` + `llm_gateway.py`; provenance model in `finops/evidence.py` |
| Identity & Master Data | customers, aliases, relationships | **Module**. Shares a transactional boundary with the ledger | ✅ partial (customers, aliases, verified memory). ⏳ parent/subsidiary graph, bank accounts |
| Payment Lifecycle | payment states, reversals, retries | **Merged with Invoice & Ledger**: allocations need both in one transaction | ✅ `ledger.py` (pending → booked → reversed, compensating reversals) |
| Invoice & Ledger | invoices, adjustments, allocations, periods, journals | **Module, the system of record** | ✅ `ledger.py`, `store.py` |
| Reconciliation | candidates, scoring, assignment, plans | **Module** (stateless core) | ✅ `recon/` + `reconciliation.py` |
| Policy & Decision | autonomy, limits, approvals | **Library**, called in-process (a network hop adds failure modes and no value) | ✅ `policy.py` |
| Exception Management | cases, history, resolutions | **Module** | ✅ `exceptions.py` |
| Workflow Orchestrator | runs, steps, leases | **Module** | ✅ `workflow.py` |
| Audit & Observability | audit chain, metrics, traces | **Module.** The audit log is in the same DB transaction as every change | ✅ hash-chained audit; ✅ logs/metrics; 📐 distributed traces |
| Integration | external system adapters | **Module** | ✅ framework + 3 adapters; ⏳ live bank/ERP |
| Notification | outbound messages | **Outbox consumer.** It can never roll back a financial fact | 📐 (dispatcher path tested with a failing consumer; no real channel) |

**Conclusion:** one deployable **modular monolith**. Module boundaries are enforced by package structure and by the rule that only `ledger.py` writes financial tables. The outbox lets asynchronous workers attach later without changing the core. ADR-001 records the comparison.

## 3. Financial data model

**Separate, first-class objects:**
- `payments`: the bank fact. Amount, currency and entity are immutable (trigger).
- `invoices`: amount immutable; changes arrive as adjustments.
- `adjustments`: signed, append-only. Credit notes, debit notes, fees, TDS, discounts, write-offs, FX differences, and reversal compensation.
- `allocations`: payment ↔ invoice, with `pay_minor` in the payment currency, `inv_minor` in the invoice currency and `fx_rate`. Append-only.
- `allocation_reversals`: corrections create rows here; nothing is deleted.
- `decisions`: why. Evidence, explanation, confidence, policy verdict and actor.
- `journal_entries`: proposed, balanced per currency (checked).
- `exceptions`, `documents`, `fx_rates`, `periods`, `memory_facts`.

**Relationships supported:**
- 1:1, 1:N (batch), N:1 (split) and N:M, via allocation lines produced by the waterfall planner.
- Partial settlement: open amount = amount + Σ adjustments − Σ live allocations.
- Overpayment: the remainder stays unallocated, is visible and is re-offered.

**Invariants**, enforced by database triggers, so they hold for any writer and any process:

| # | Invariant |
|---|---|
| I1 | Σ live allocations of a payment ≤ payment amount |
| I2 | Σ live allocations of an invoice ≤ invoice amount + Σ adjustments |
| I3 | Allocation currencies equal the payment's and the invoice's currency |
| I4 | Same-currency lines are 1:1. Cross-currency lines carry a positive rate, and the service checks the ratio is within 3% |
| I5 | No allocation across legal entities or tenants |
| I6 | Only `booked` payments and `open` invoices take allocations; a reversed payment takes none |
| I7 | An adjustment never pushes the open amount below what is already allocated |
| I8 | Events, allocations, adjustments, reversals and the audit log are append-only |
| I9 | Locked periods take no new allocation, adjustment or reversal; history stays in its original period |
| I10 | Journal entries balance per currency |

`LedgerService.check_invariants` independently recomputes I1, I2, I6 (reversed) and I10 from raw rows. Tests run it after every random operation.

**Money:** `finops.money.Money`. Integer minor units, an ISO-4217 exponent table (INR, USD, EUR, GBP, SGD, AED: 2; JPY: 0; KWD, BHD: 3; more can be registered), Decimal parsing, half-even rounding, largest-remainder allocation and explicit-rate conversion. Mixing currencies is a type error.

## 4. Events and delivery

**Envelope:** `finops/events.py`. Fields: event id, tenant, type, schema version, aggregate id and version, source, occurred and recorded timestamps, correlation and causation ids, idempotency key, classification, payload.

**Registered types:** all 18 named in the brief, plus `AllocationReversed`.

| Protection | Mechanism |
|---|---|
| Idempotent producers | `UNIQUE(tenant, idempotency_key)`. Keys come from business facts, never from clocks or random values |
| Idempotent consumers | `Inbox.handle`: the (consumer, event) record is written in the consumer's own transaction |
| Durable publication | Transactional outbox, written in the same transaction as the state change |
| Failure | Retries with backoff, then a dead-letter queue, then `replay_dead_letters` after the fix |
| Replay | `Dispatcher.replay(consumer, tenant)` rebuilds a projection from the log |
| Versioning | Upcasters chain old payloads forward; newer-than-reader events are refused |
| Ordering | `AggregateSequencer` parks early versions and drops stale ones |
| Correlation | Envelope fields; `obs.TRACE` context var |

Delivery is at-least-once everywhere. Nothing relies on exactly-once.

## 5. Workflows and recovery

`workflow.py`:
- **Runs:** idempotent on `run_id`, so the same batch can't run twice.
- **Steps:** checkpointed with their output; a resumed run skips completed steps.
- **Leases:** each carries a fencing token. A checkpoint (or `heartbeat()`) from a worker that lost its lease raises `LeaseLost`.
- **Steps that move money** are idempotent on their own keys: `commit_plan` on `decision_id`, imports on `payment_id` and fingerprint. A crash between the side effect and the checkpoint therefore cannot apply money twice. A real `os._exit` crash test shows this.

Sagas/compensation: `reverse_payment` and `reverse_decision` are compensating actions, and exception resolution is one transaction. There is no distributed transaction anywhere.

## 6. Autonomy, policy, agents

- **Policy** (`policy.py`) is pure and deterministic. It evaluates (principal, action, context) and returns allow, needs_approval or deny, with reasons and a policy version.
  - Levels 0–5. Level 4 (journal posting) and Level 5 (payments, beneficiary changes, refunds) are off by default.
  - Level 5 needs an allow-list, a limit, and a `human:` approver who is not the proposer.
  - Agent or model principals are always denied Level 5.
  - Missing context means deny.
- **Autonomous path:** an engine match, then policy (confidence ≥ break-even, amount limit, fee/gateway adjustments only, ≤ 2.5%, FX gap ≤ 1%, no suspect line, no unapplied remainder, period open), then commit.
- **Everything else** becomes an exception with the planned allocation as its recommendation.
- **Agents** (`agents.py`) get typed tools only: `get_*`, `search_evidence`, `propose_allocation`, `validate_allocation`, `create_exception` (restricted kinds) and `request_approval`.
  - Every argument is validated.
  - Every call is checked against the principal's scopes and audited.
  - Calls are tenant-scoped by construction and limited by count and deadline.
  - There is no commit tool.
- **The investigator agent is deterministic on purpose.** Nothing in today's exception kinds needs language reasoning that code can't do reliably (ADR-007).
- **Skills** (`skills.py`): versioned, declarative procedures selected by exception kind.

## 7. Evidence and learning

- **`evidence.py`:** `FactKind` tiers, from model claim up to human-confirmed, with full `Provenance`.
  - `resolve()` decides by authority tier, then independent corroboration; it never decides by recency alone.
  - Model-only evidence resolves to `unsupported`.
  - Status today: the engine's claims carry source and extractor, but they don't yet carry `Provenance` objects end to end (⏳).
- **`memory.py`:** facts move from hypothesis to verified to disputed or retired.
  - **Gating:** promotion needs ≥2 *distinct* human/integration confirmers and no live contradiction.
  - **Bound evidence:** strong evidence kinds are tied to principal prefixes.
  - **Expiry:** weak evidence never extends a fact's life.
  - **Scope:** one tenant and one subject.
  - **Feedback loop:** verified aliases flow into the engine's customer list on the next run.

## 8. Model governance

`model_gateway.py`:
- **Routing:** per-task routes of (provider, model, prompt version), falling back in order.
- **Resilience:** a circuit breaker per provider; a cache keyed by model, prompt version and input; deadlines.
- **Budget:** a shared budget reserved under `BEGIN IMMEDIATE`, so concurrent processes can't each spend it. Unmetered providers are serialised so each call's cost is attributed correctly. A test found the bug this fixes.
- **Records:** per-model stats.
- **Outage behaviour:** if every provider is down the gateway returns `None` and the deterministic path continues. Tested: the dev data still yields more than 80 matches.
- **Engine integration:** `KitLLMAdapter` lets the unchanged engine use the gateway.

## 9. Deployment profiles (designed, ADR-010)

1. **Local / single machine:** one process, SQLite file. This is today's code.
2. **Containerised:** the same image, with PostgreSQL replacing SQLite. The schema translates directly: triggers become constraints plus `SELECT … FOR UPDATE` in `commit_plan`, and `BEGIN IMMEDIATE` becomes `SERIALIZABLE`. A Docker Compose stack: app, PostgreSQL, one worker.
3. **Horizontal workers:** N workers sharing PostgreSQL. Leases and fencing, the inbox and DB invariants already assume multiple processes.
4. **Extracted services:** only Document Intelligence (sandbox, GPU/LLM, untrusted files), and Integration (credentials, vendor rate limits) if needed.

Kubernetes is not needed before profile 3 runs out.

## 10. Scope honesty

| Area | State |
|---|---|
| AR cash application | ✅ Engine + platform |
| AP | 📐 Not implemented; data requirements are in the roadmap |
| Treasury | ⏳ Balance continuity and coverage checks only |
| Close | ✅ Period locks and balanced journal *proposals*; ⏳ posting to a GL, accruals |
| Intelligence questions | ⏳ The roadmap lists the data each needs; the current dataset can't support most of them |

Tax and jurisdiction: `entities.jurisdiction` exists, but there are no tax modules. TDS and discounts are recognised as deduction kinds and always routed to a human. The platform makes **no compliance claim**.
