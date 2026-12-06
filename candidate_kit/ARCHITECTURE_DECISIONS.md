# Architecture decision records

Format: context → options → decision → consequences. "Revisit when" names the evidence that would change the decision.

## ADR-001: Modular monolith with an outbox, not microservices

**Context.**
- Today's volume is about 2,500 invoices and 2,500 bank lines per run. The engine takes 33–37 s at 1.5× that, and the platform adds about 1 s per 160 invoices.
- Correctness depends on a payment and an invoice changing in **one** transaction.

| | Modular monolith | + async workers & durable messaging | Microservices |
|---|---|---|---|
| Reliability | One DB, one failure domain; simplest recovery | Same core; workers isolate slow or untrusted work | Partial failures everywhere; sagas for every allocation |
| Performance | In-process calls | Same + queue latency off the critical path | Network hops on the hot path |
| Deployment | One artefact | One artefact + worker role | N pipelines, versions, contracts |
| Consistency | ACID across payment, invoice and allocation | ACID core; eventual consistency only for projections | Allocation spans the Payment and Invoice services: distributed transaction or saga |
| Testing | Unit + process-level | + chaos on the queue | Contract tests, environments, distributed chaos |
| Operating cost | Lowest | Low | Highest |
| Scaling | Vertical + read replicas | Horizontal workers (leases already built) | Per-service |
| Failure isolation | Weak (one bad PDF could crash it) | Good where it matters (documents and LLM in workers) | Strong but costly |
| Development velocity | Highest now | High | Lowest early |
| Extensibility | Good if boundaries are enforced | Good | Good, at a price |

**Decision.**
- A modular monolith with a transactional outbox and lease-based workers. It is "monolith + async workers", deployed as one image.
- The one boundary planned for early extraction is **Document Intelligence**, for untrusted-input isolation and resource profile, not for scale.

**Revisit when** any of these holds:
- a module needs a different release cadence owned by another team;
- one tenant's load exceeds a single PostgreSQL primary;
- document processing needs sandboxing beyond process isolation.

## ADR-002: Invariants live in the database

**Context.**
- Two workers can race for one payment, and in-process locks don't cross processes.

**Decision.**
- Every allocation invariant is a trigger or CHECK, and every write runs in `BEGIN IMMEDIATE`.
- The service layer validates too, for better error messages, but it is not the guard.

**Evidence.**
- Eight processes raced for one payment: exactly one commit succeeded.
- Raw SQL bypassing the service was refused.
- 300 random operations left 0 invariant violations.

**Consequence.**
- PostgreSQL migration must translate triggers into constraints and row locks. This is listed as a migration risk.

## ADR-003: Append-only financial history, corrections as new records

**Decision.**
- Allocations, adjustments, events and the audit log cannot be updated or deleted. Triggers abort the attempt.
- Reversal adds `allocation_reversals` rows and compensating adjustments.
- Locked-period history stays where it is; corrections land in the open period.
- The audit log is hash-chained, so tampering by someone who drops the triggers is detected; the test does exactly that.

## ADR-004: At-least-once delivery, idempotency everywhere

**Decision.**
- Producers use deterministic idempotency keys.
- Consumers use an inbox inside their own transaction.
- Imports are idempotent on source id and on rail-reference fingerprint.
- Commits are idempotent on decision id; decision ids hash the group and the engine version.
- Workflows are idempotent on run id.

**Rejected:** exactly-once broker semantics, which would be a false sense of safety; and distributed transactions.

## ADR-005: The engine stays a pure component behind a port

**Decision.**
- `recon/` keeps its file-based API (needed for `solve.py`).
- The platform exports *open* ledger state to a temp folder in the kit format and maps groups back to plans.

**Why.**
- Zero changes to the assignment contract.
- Incremental runs fall out naturally: allocated items aren't exported again.
- The engine can be replaced or versioned (`ENGINE_VERSION` is part of the decision id).

**Cost.**
- The file round-trip costs about 0.2 s per dev-size run.

## ADR-006: Bounded autonomy by action level and risk, not by confidence alone

**Decision.**
- Levels 0–5 (`policy.py`).
- An automatic commit needs every condition: engine "match", confidence ≥ break-even, amount within limit, only fee or gateway adjustments within absolute and fractional limits, FX gap within spread, no suspect line, no remainder, period open, currency enabled.
- Customer-claimed deductions (TDS, discount, unexplained shortfall) always go to a human. On dev this held back 2 of the 92 matches the engine would have made.
- Level 5 is off; a model can never authorise it; it needs a different human approver.

**Evidence.**
- On dev: 90 commits, 90 exactly right.

## ADR-007: No LLM agents in the financial path yet

**Context.**
- The brief proposed nine agents.

**Assessment.**
- **Document Intelligence:** language understanding genuinely helps here. It already exists (scan transcription), behind the gateway, and its output passes the same deterministic parser as any email.
- **Every other proposed agent** has work that deterministic code does reliably today:
  - Customer Intelligence: alias matching and verified memory.
  - Payment Investigation: UTR and amount links.
  - Reconciliation Specialist: the engine.
  - Exception Resolution: the skill procedures.
  - Accounting Policy: the policy engine.
  - Audit: the invariant checker and audit chain.
  - QA: the test layers.

**Decision.**
- Build the *agent boundary* now: typed tools, scopes, validation, budgets, deadlines, audit, a propose-only contract and skills.
- Ship a deterministic investigator through that boundary.
- An LLM narrator may later attach explanations to cases, but never data the ledger consumes.

**Revisit when** exception resolution logs show recurring cases that need free-text understanding the parsers miss.

## ADR-008: Learning only from verified outcomes

**Decision.**
- Memory facts need at least two distinct human or integration confirmers.
- Strong evidence kinds are bound to principal prefixes.
- Contradictions dispute a fact; weak evidence never extends its life; facts expire.
- The engine's rules and weights are never changed by production learning. Changes go through code review and the regression suites (including the 220 generated worlds) and shadow comparison, using `tools/platform_eval.py` on the same input.

## ADR-009: Model gateway owns budget, fallback and governance

**Decision.**
- Provider-independent routes with prompt versions, per-provider breakers, a cache, deadlines, and a budget reserved in the shared store.

**Found by test.**
- Cost attribution by running-total delta was wrong under concurrency. Unmetered providers are now serialised; metered providers report per-call cost.

## ADR-010: Deployment

**Decision.**
- Docker Compose (app, PostgreSQL, worker) is the first production shape. Kubernetes is not needed until there are many workers or tenants.

**Requirements before any production claim:**
- PostgreSQL port of `store.py` with the invariant tests re-run against it;
- backups with a tested restore;
- secrets in a vault, with no keys in code or logs (`obs.redact`);
- graceful shutdown that stops taking leases.

**Proposed objectives** (not yet measured in production):
- RPO ≤ 5 min (WAL archiving);
- RTO ≤ 1 h;
- reconciliation of a daily batch within 15 min of feed arrival;
- 0 known invariant violations.

## ADR-011: Jurisdiction and tax as policy modules (designed only)

**Decision.**
- `entities.jurisdiction` selects a policy module: tax kinds, withholding rules, invoice-number formats, rounding and retention.
- None is implemented. INR rules are not hard-coded in the platform; the only India-specific logic is in the engine's description parsing.
- The platform makes no compliance claim.
