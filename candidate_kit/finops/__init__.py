"""finops: the finance-operations platform around the Kestrel reconciliation engine (recon/).

recon/ stays a pure, standalone component (it still powers solve.py). finops/ adds what a real system
needs around it: a durable ledger with database-enforced invariants, events with idempotent delivery,
durable workflows, connectors, policy-bounded autonomy, exceptions, controlled learning and audit.
See PLATFORM_ARCHITECTURE.md.
"""
