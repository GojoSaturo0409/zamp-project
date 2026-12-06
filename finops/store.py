"""Durable store (SQLite, WAL). Financial invariants live in the database, not in process memory.

Why the database: two workers in two processes cannot share an in-memory lock, but they share this
file. Every write runs in BEGIN IMMEDIATE (one writer at a time across processes) and the triggers
below reject any row that would break an invariant, whatever code path inserted it:

  * a payment is never allocated beyond its amount;  an invoice never beyond its open amount
  * allocation currencies equal the payment's and the invoice's currency
  * a payment and an invoice of different legal entities are never allocated to each other
  * a reversed payment takes no new allocation; an allocation is reversed at most once
  * events, allocations, adjustments and the audit log are append-only (UPDATE/DELETE abort)

SQLite is the single-node/dev implementation of the Store port; PostgreSQL is the production
target (same schema, CHECK/trigger logic as constraints, SERIALIZABLE or SELECT ... FOR UPDATE).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import threading
import time

SCHEMA = r"""
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL, tenant_id TEXT NOT NULL,
  event_type TEXT NOT NULL, schema_version INTEGER NOT NULL, aggregate_id TEXT NOT NULL, aggregate_version INTEGER,
  source TEXT NOT NULL, occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL, correlation_id TEXT, causation_id TEXT,
  idempotency_key TEXT NOT NULL, classification TEXT NOT NULL, payload TEXT NOT NULL,
  UNIQUE(tenant_id, idempotency_key));
CREATE INDEX IF NOT EXISTS ev_agg ON events(tenant_id, aggregate_id, seq);
CREATE TABLE IF NOT EXISTS outbox(event_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, topic TEXT NOT NULL,
  dispatched_at TEXT, attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0, last_error TEXT);
CREATE TABLE IF NOT EXISTS webhook_seen(signature TEXT PRIMARY KEY, seen_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tool_calls(principal TEXT PRIMARY KEY, n INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS outbox_leases(event_id TEXT PRIMARY KEY, owner TEXT NOT NULL, until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS inbox(consumer TEXT NOT NULL, event_id TEXT NOT NULL, processed_at TEXT NOT NULL,
  PRIMARY KEY(consumer, event_id));
CREATE TABLE IF NOT EXISTS dead_letters(id INTEGER PRIMARY KEY AUTOINCREMENT, consumer TEXT NOT NULL,
  event_id TEXT NOT NULL, error TEXT, at TEXT NOT NULL, replayed INTEGER NOT NULL DEFAULT 0, UNIQUE(consumer, event_id));

CREATE TABLE IF NOT EXISTS entities(tenant_id TEXT, entity_id TEXT, name TEXT, functional_currency TEXT NOT NULL,
  jurisdiction TEXT NOT NULL, PRIMARY KEY(tenant_id, entity_id));
CREATE TABLE IF NOT EXISTS customers(tenant_id TEXT, customer_id TEXT, entity_id TEXT NOT NULL, legal_name TEXT,
  aliases TEXT NOT NULL DEFAULT '[]', notes TEXT, PRIMARY KEY(tenant_id, customer_id));
CREATE TABLE IF NOT EXISTS payments(tenant_id TEXT, payment_id TEXT, entity_id TEXT NOT NULL, account_id TEXT NOT NULL,
  currency TEXT NOT NULL, amount_minor INTEGER NOT NULL, value_date TEXT NOT NULL, booking_date TEXT,
  status TEXT NOT NULL CHECK(status IN ('pending','booked','reversed')), payer_text TEXT, reference TEXT, remittance TEXT,
  source TEXT NOT NULL, fingerprint TEXT, version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(tenant_id, payment_id), UNIQUE(tenant_id, fingerprint));
CREATE TABLE IF NOT EXISTS invoices(tenant_id TEXT, invoice_id TEXT, entity_id TEXT NOT NULL, customer_id TEXT NOT NULL,
  invoice_no TEXT, po_number TEXT, description TEXT, currency TEXT NOT NULL,
  amount_minor INTEGER NOT NULL CHECK(amount_minor > 0), issue_date TEXT, due_date TEXT,
  status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','cancelled')), version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(tenant_id, invoice_id));
-- signed: credit notes / fees / TDS / discounts / write-offs reduce the open amount (negative); debit notes add
CREATE TABLE IF NOT EXISTS adjustments(tenant_id TEXT, adjustment_id TEXT, invoice_id TEXT NOT NULL,
  kind TEXT NOT NULL, amount_minor INTEGER NOT NULL, currency TEXT NOT NULL, reason TEXT, decision_id TEXT,
  period TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(tenant_id, adjustment_id));
CREATE TABLE IF NOT EXISTS allocations(tenant_id TEXT, allocation_id TEXT, payment_id TEXT NOT NULL,
  invoice_id TEXT NOT NULL, pay_minor INTEGER NOT NULL CHECK(pay_minor > 0), pay_currency TEXT NOT NULL,
  inv_minor INTEGER NOT NULL CHECK(inv_minor > 0), inv_currency TEXT NOT NULL, fx_rate TEXT,
  decision_id TEXT, actor TEXT NOT NULL, period TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY(tenant_id, allocation_id));
CREATE INDEX IF NOT EXISTS al_pay ON allocations(tenant_id, payment_id);
CREATE INDEX IF NOT EXISTS al_inv ON allocations(tenant_id, invoice_id);
CREATE TABLE IF NOT EXISTS allocation_reversals(tenant_id TEXT, allocation_id TEXT, reason TEXT NOT NULL,
  period TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(tenant_id, allocation_id));
CREATE TABLE IF NOT EXISTS fx_rates(tenant_id TEXT, day TEXT, currency TEXT, quote TEXT NOT NULL, rate TEXT NOT NULL,
  source TEXT NOT NULL, PRIMARY KEY(tenant_id, day, currency, quote));
CREATE TABLE IF NOT EXISTS documents(tenant_id TEXT, document_id TEXT, sha256 TEXT NOT NULL, name TEXT,
  kind TEXT, content BLOB, source TEXT, received_at TEXT, PRIMARY KEY(tenant_id, document_id));
CREATE INDEX IF NOT EXISTS doc_sha ON documents(tenant_id, sha256);
CREATE TABLE IF NOT EXISTS periods(tenant_id TEXT, entity_id TEXT, period TEXT, locked_at TEXT NOT NULL,
  locked_by TEXT NOT NULL, PRIMARY KEY(tenant_id, entity_id, period));
CREATE TABLE IF NOT EXISTS decisions(tenant_id TEXT, decision_id TEXT, kind TEXT NOT NULL, outcome TEXT NOT NULL,
  payment_ids TEXT, invoice_ids TEXT, confidence REAL, evidence TEXT, explanation TEXT, policy TEXT, actor TEXT,
  model_version TEXT, created_at TEXT NOT NULL, PRIMARY KEY(tenant_id, decision_id));
CREATE TABLE IF NOT EXISTS journal_entries(tenant_id TEXT, entry_id TEXT, status TEXT NOT NULL, lines TEXT NOT NULL,
  memo TEXT, decision_id TEXT, period TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(tenant_id, entry_id));
CREATE TABLE IF NOT EXISTS exceptions(tenant_id TEXT, exception_id TEXT, kind TEXT NOT NULL, status TEXT NOT NULL,
  priority REAL NOT NULL, subject TEXT, payment_ids TEXT, invoice_ids TEXT, amount_minor INTEGER, currency TEXT,
  summary TEXT, evidence TEXT, recommendation TEXT, resolution TEXT, resolved_by TEXT, history TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(tenant_id, exception_id));
CREATE TABLE IF NOT EXISTS workflow_runs(run_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, workflow TEXT NOT NULL,
  status TEXT NOT NULL, input TEXT, lease_owner TEXT, lease_until REAL NOT NULL DEFAULT 0, fencing INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS workflow_steps(run_id TEXT, step TEXT, status TEXT NOT NULL, output TEXT,
  attempts INTEGER NOT NULL DEFAULT 0, error TEXT, updated_at TEXT NOT NULL, PRIMARY KEY(run_id, step));
CREATE TABLE IF NOT EXISTS memory_facts(tenant_id TEXT, fact_id TEXT, subject TEXT NOT NULL, predicate TEXT NOT NULL,
  value TEXT NOT NULL, status TEXT NOT NULL, support TEXT NOT NULL, contradictions TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1, expires_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY(tenant_id, fact_id), UNIQUE(tenant_id, subject, predicate, value));
CREATE TABLE IF NOT EXISTS llm_budget(scope TEXT PRIMARY KEY, limit_usd REAL NOT NULL, reserved_usd REAL NOT NULL DEFAULT 0,
  spent_usd REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS audit_log(seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT NOT NULL, actor TEXT NOT NULL,
  action TEXT NOT NULL, subject TEXT, detail TEXT, at TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watermarks(tenant_id TEXT, source TEXT, account_id TEXT, covered_from TEXT, covered_to TEXT,
  last_seq TEXT, last_closing_minor INTEGER, PRIMARY KEY(tenant_id, source, account_id));

-- ---------- invariants ----------
CREATE TRIGGER IF NOT EXISTS events_immutable_u BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_immutable_d BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_immutable_u BEFORE UPDATE ON audit_log BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_immutable_d BEFORE DELETE ON audit_log BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS alloc_immutable_u BEFORE UPDATE ON allocations BEGIN SELECT RAISE(ABORT, 'allocations are append-only; reverse instead'); END;
CREATE TRIGGER IF NOT EXISTS alloc_immutable_d BEFORE DELETE ON allocations BEGIN SELECT RAISE(ABORT, 'allocations are append-only; reverse instead'); END;
CREATE TRIGGER IF NOT EXISTS adj_immutable_u BEFORE UPDATE ON adjustments BEGIN SELECT RAISE(ABORT, 'adjustments are append-only'); END;
CREATE TRIGGER IF NOT EXISTS adj_immutable_d BEFORE DELETE ON adjustments BEGIN SELECT RAISE(ABORT, 'adjustments are append-only'); END;
CREATE TRIGGER IF NOT EXISTS rev_immutable_d BEFORE DELETE ON allocation_reversals BEGIN SELECT RAISE(ABORT, 'reversals are append-only'); END;
CREATE TRIGGER IF NOT EXISTS payment_amount_fixed BEFORE UPDATE OF amount_minor, currency, entity_id ON payments
  BEGIN SELECT RAISE(ABORT, 'a payment amount, currency or entity never changes; book a correction'); END;
CREATE TRIGGER IF NOT EXISTS invoice_amount_fixed BEFORE UPDATE OF amount_minor, currency, entity_id, customer_id ON invoices
  BEGIN SELECT RAISE(ABORT, 'an invoice amount never changes; book an adjustment'); END;

CREATE TRIGGER IF NOT EXISTS alloc_invariants BEFORE INSERT ON allocations BEGIN
  SELECT RAISE(ABORT, 'unknown payment') WHERE NOT EXISTS (SELECT 1 FROM payments WHERE tenant_id=NEW.tenant_id AND payment_id=NEW.payment_id);
  SELECT RAISE(ABORT, 'unknown invoice') WHERE NOT EXISTS (SELECT 1 FROM invoices WHERE tenant_id=NEW.tenant_id AND invoice_id=NEW.invoice_id);
  SELECT RAISE(ABORT, 'payment is not booked') WHERE (SELECT status FROM payments WHERE tenant_id=NEW.tenant_id AND payment_id=NEW.payment_id) <> 'booked';
  SELECT RAISE(ABORT, 'invoice is not open') WHERE (SELECT status FROM invoices WHERE tenant_id=NEW.tenant_id AND invoice_id=NEW.invoice_id) <> 'open';
  SELECT RAISE(ABORT, 'payment currency mismatch') WHERE (SELECT currency FROM payments WHERE tenant_id=NEW.tenant_id AND payment_id=NEW.payment_id) <> NEW.pay_currency;
  SELECT RAISE(ABORT, 'invoice currency mismatch') WHERE (SELECT currency FROM invoices WHERE tenant_id=NEW.tenant_id AND invoice_id=NEW.invoice_id) <> NEW.inv_currency;
  SELECT RAISE(ABORT, 'cross-entity allocation') WHERE (SELECT entity_id FROM payments WHERE tenant_id=NEW.tenant_id AND payment_id=NEW.payment_id)
       <> (SELECT entity_id FROM invoices WHERE tenant_id=NEW.tenant_id AND invoice_id=NEW.invoice_id);
  SELECT RAISE(ABORT, 'same-currency allocation must be 1:1') WHERE NEW.pay_currency = NEW.inv_currency AND NEW.pay_minor <> NEW.inv_minor;
  SELECT RAISE(ABORT, 'cross-currency allocation without an FX rate') WHERE NEW.pay_currency <> NEW.inv_currency
       AND (NEW.fx_rate IS NULL OR CAST(NEW.fx_rate AS REAL) <= 0);
  SELECT RAISE(ABORT, 'payment over-allocated') WHERE
    (SELECT COALESCE(SUM(a.pay_minor),0) FROM allocations a WHERE a.tenant_id=NEW.tenant_id AND a.payment_id=NEW.payment_id
       AND NOT EXISTS (SELECT 1 FROM allocation_reversals r WHERE r.tenant_id=a.tenant_id AND r.allocation_id=a.allocation_id))
    + NEW.pay_minor > (SELECT amount_minor FROM payments WHERE tenant_id=NEW.tenant_id AND payment_id=NEW.payment_id);
  SELECT RAISE(ABORT, 'invoice over-settled') WHERE
    (SELECT COALESCE(SUM(a.inv_minor),0) FROM allocations a WHERE a.tenant_id=NEW.tenant_id AND a.invoice_id=NEW.invoice_id
       AND NOT EXISTS (SELECT 1 FROM allocation_reversals r WHERE r.tenant_id=a.tenant_id AND r.allocation_id=a.allocation_id))
    + NEW.inv_minor >
    (SELECT amount_minor FROM invoices WHERE tenant_id=NEW.tenant_id AND invoice_id=NEW.invoice_id)
    + (SELECT COALESCE(SUM(amount_minor),0) FROM adjustments WHERE tenant_id=NEW.tenant_id AND invoice_id=NEW.invoice_id);
END;
CREATE TRIGGER IF NOT EXISTS adj_invariants BEFORE INSERT ON adjustments BEGIN
  SELECT RAISE(ABORT, 'adjustment currency mismatch') WHERE (SELECT currency FROM invoices WHERE tenant_id=NEW.tenant_id AND invoice_id=NEW.invoice_id) <> NEW.currency;
  SELECT RAISE(ABORT, 'adjustment would make open amount negative or below allocations') WHERE
    (SELECT amount_minor FROM invoices WHERE tenant_id=NEW.tenant_id AND invoice_id=NEW.invoice_id)
    + (SELECT COALESCE(SUM(amount_minor),0) FROM adjustments WHERE tenant_id=NEW.tenant_id AND invoice_id=NEW.invoice_id)
    + NEW.amount_minor <
    (SELECT COALESCE(SUM(a.inv_minor),0) FROM allocations a WHERE a.tenant_id=NEW.tenant_id AND a.invoice_id=NEW.invoice_id
       AND NOT EXISTS (SELECT 1 FROM allocation_reversals r WHERE r.tenant_id=a.tenant_id AND r.allocation_id=a.allocation_id));
END;
CREATE TRIGGER IF NOT EXISTS reversal_exists BEFORE INSERT ON allocation_reversals BEGIN
  SELECT RAISE(ABORT, 'unknown allocation') WHERE NOT EXISTS (SELECT 1 FROM allocations WHERE tenant_id=NEW.tenant_id AND allocation_id=NEW.allocation_id);
END;
"""


class InvariantViolation(Exception):
    """The database refused a write that would break a financial invariant."""


class ConcurrencyConflict(Exception):
    """Optimistic version check failed: someone else changed the row first."""


def _hash(prev: str, record: dict) -> str:
    return hashlib.sha256((prev + json.dumps(record, sort_keys=True, default=str)).encode()).hexdigest()


class Store:
    """One connection per thread; writes through `tx()` (BEGIN IMMEDIATE)."""

    def __init__(self, path: str, busy_timeout_ms: int = 30000):
        self.path = path
        self.busy_timeout_ms = busy_timeout_ms
        self._local = threading.local()
        self.conn.executescript(SCHEMA)     # idempotent DDL (IF NOT EXISTS); executescript manages its own tx

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, isolation_level=None, timeout=self.busy_timeout_ms / 1000,
                                check_same_thread=True)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
            c.execute("PRAGMA synchronous=FULL")
            self._local.conn = c
        return c

    @contextlib.contextmanager
    def tx(self):
        c = self.conn
        if c.in_transaction:          # nested: join the outer transaction
            yield c
            return
        for attempt in range(50):
            try:
                c.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) and "busy" not in str(e):
                    raise
                time.sleep(0.01 * (attempt + 1))
        else:
            raise sqlite3.OperationalError("database is locked (gave up)")
        try:
            yield c
        except sqlite3.IntegrityError as e:
            c.execute("ROLLBACK")
            raise InvariantViolation(str(e)) from None
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    def q(self, sql, *args):
        return self.conn.execute(sql, args).fetchall()

    def q1(self, sql, *args):
        return self.conn.execute(sql, args).fetchone()

    # ---------- audit (hash-chained, append-only) ----------
    def audit(self, c, tenant_id, actor, action, subject, detail, at):
        prev = c.execute("SELECT hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
        prev = prev[0] if prev else "genesis"
        rec = {"tenant_id": tenant_id, "actor": actor, "action": action, "subject": subject, "detail": detail, "at": at}
        c.execute("INSERT INTO audit_log(tenant_id,actor,action,subject,detail,at,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?)",
                  (tenant_id, actor, action, subject, json.dumps(detail, sort_keys=True, default=str), at, prev,
                   _hash(prev, rec)))

    def verify_audit_chain(self) -> tuple[bool, int | None]:
        """Recompute every hash; returns (ok, first bad seq). Detects edits made outside the triggers."""
        prev = "genesis"
        for r in self.q("SELECT * FROM audit_log ORDER BY seq"):
            rec = {"tenant_id": r["tenant_id"], "actor": r["actor"], "action": r["action"], "subject": r["subject"],
                   "detail": r["detail"], "at": r["at"]}
            rec["detail"] = json.loads(r["detail"]) if r["detail"] else r["detail"]
            if r["prev_hash"] != prev or _hash(prev, rec) != r["hash"]:
                return False, r["seq"]
            prev = r["hash"]
        return True, None

    # ---------- events + outbox (same transaction as the state change) ----------
    def append_event(self, c, env, topic="finops") -> bool:
        """Insert event and its outbox row. Returns False if this idempotency key was already recorded."""
        cur = c.execute(
            "INSERT OR IGNORE INTO events(event_id,tenant_id,event_type,schema_version,aggregate_id,aggregate_version,"
            "source,occurred_at,recorded_at,correlation_id,causation_id,idempotency_key,classification,payload) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (env.event_id, env.tenant_id, env.event_type, env.schema_version, env.aggregate_id, env.aggregate_version,
             env.source, env.occurred_at, env.recorded_at, env.correlation_id, env.causation_id, env.idempotency_key,
             env.classification, json.dumps(env.payload, sort_keys=True, default=str)))
        if cur.rowcount == 0:
            return False
        c.execute("INSERT INTO outbox(event_id, tenant_id, topic) VALUES(?,?,?)", (env.event_id, env.tenant_id, topic))
        return True

    def events(self, tenant_id, after_seq=0, types=None):
        rows = self.q("SELECT * FROM events WHERE tenant_id=? AND seq>? ORDER BY seq", tenant_id, after_seq)
        return [r for r in rows if not types or r["event_type"] in types]
