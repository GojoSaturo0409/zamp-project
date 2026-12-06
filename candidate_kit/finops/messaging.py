"""Transactional outbox dispatcher and idempotent inbox consumers, with retries, a DLQ and replay.

At-least-once: the dispatcher may deliver an event twice (crash between handler and mark). Consumers use
`Inbox.handle`, which records (consumer, event_id) in the SAME transaction as the consumer's own writes,
so a redelivery is a no-op. Handlers that call outside systems (email, webhooks) must pass the event_id
as the external idempotency key.
"""

from __future__ import annotations

import json
import time

from . import events as ev
from .store import Store


class Inbox:
    def __init__(self, store: Store, consumer: str):
        self.s, self.consumer = store, consumer

    def handle(self, event_row, fn) -> bool:
        """Run fn(conn, envelope_dict) exactly once per event for this consumer. Returns False if already done."""
        with self.s.tx() as c:
            if c.execute("SELECT 1 FROM inbox WHERE consumer=? AND event_id=?", (self.consumer, event_row["event_id"])).fetchone():
                return False
            version, payload = ev.upcast(event_row["event_type"], event_row["schema_version"], json.loads(event_row["payload"]))
            fn(c, {**dict(event_row), "schema_version": version, "payload": payload})
            c.execute("INSERT INTO inbox VALUES(?,?,?)", (self.consumer, event_row["event_id"],
                                                         time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
            return True


class Dispatcher:
    """Delivers outbox rows to subscribers. A failing subscriber never rolls back the business transaction
    that produced the event: it is retried with backoff, then dead-lettered, and can be replayed."""

    def __init__(self, store: Store, max_attempts=5, base_backoff_s=0.0, lease_s=60.0, owner=None):
        import os
        import uuid
        self.s = store
        self.lease_s = lease_s
        self.owner = owner or f"{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.subs: dict[str, list] = {}
        self.max_attempts, self.base_backoff_s = max_attempts, base_backoff_s

    def subscribe(self, consumer: str, fn, types=None):
        self.subs[consumer] = [fn, set(types or [])]

    def run_once(self, now=None) -> dict:
        now = now if now is not None else time.time()
        stats = {"delivered": 0, "failed": 0, "dead": 0}
        rows = self.s.q("SELECT o.*, e.* FROM outbox o JOIN events e ON e.event_id=o.event_id "
                        "WHERE o.dispatched_at IS NULL AND o.next_attempt<=? ORDER BY e.seq LIMIT 500", now)
        for r in rows:
            # claim the row: two dispatchers never work the same event at once, so attempts are never lost
            with self.s.tx() as c:
                c.execute("DELETE FROM outbox_leases WHERE event_id=? AND until<?", (r["event_id"], now))
                c.execute("INSERT OR IGNORE INTO outbox_leases(event_id, owner, until) VALUES(?,?,?)",
                          (r["event_id"], self.owner, now + self.lease_s))
                held = c.execute("SELECT owner FROM outbox_leases WHERE event_id=?", (r["event_id"],)).fetchone()
                fresh = c.execute("SELECT dispatched_at FROM outbox WHERE event_id=?", (r["event_id"],)).fetchone()
            if held is None or held[0] != self.owner or fresh[0] is not None:
                continue
            try:
                self._deliver(r, now, stats)
            finally:
                with self.s.tx() as c:
                    c.execute("DELETE FROM outbox_leases WHERE event_id=? AND owner=?", (r["event_id"], self.owner))
        # an outbox row whose only failing consumers are dead-lettered is done for everyone else
        with self.s.tx() as c:
            c.execute("UPDATE outbox SET dispatched_at=? WHERE dispatched_at IS NULL AND attempts>=?", (str(now), self.max_attempts))
        return stats

    def _deliver(self, r, now, stats):
        errors = []
        for consumer, (fn, types) in self.subs.items():
            if types and r["event_type"] not in types:
                continue
            if self.s.q1("SELECT 1 FROM inbox WHERE consumer=? AND event_id=?", consumer, r["event_id"]):
                continue
            if self.s.q1("SELECT 1 FROM dead_letters WHERE consumer=? AND event_id=? AND replayed=0", consumer, r["event_id"]):
                continue
            try:
                Inbox(self.s, consumer).handle(r, fn)
            except Exception as e:  # noqa: BLE001 - any consumer failure is isolated
                errors.append((consumer, f"{type(e).__name__}: {e}"))
        with self.s.tx() as c:
            if not errors:
                c.execute("UPDATE outbox SET dispatched_at=? WHERE event_id=?", (str(now), r["event_id"]))
                stats["delivered"] += 1
                return
            c.execute("UPDATE outbox SET attempts=attempts+1 WHERE event_id=?", (r["event_id"],))
            attempts = c.execute("SELECT attempts FROM outbox WHERE event_id=?", (r["event_id"],)).fetchone()[0]
            if attempts >= self.max_attempts:
                for consumer, err in errors:
                    c.execute("INSERT OR REPLACE INTO dead_letters(consumer,event_id,error,at,replayed) VALUES(?,?,?,?,0)",
                              (consumer, r["event_id"], err, str(now)))
                c.execute("UPDATE outbox SET attempts=?, last_error=?, next_attempt=? WHERE event_id=?",
                          (attempts, json.dumps(errors), now, r["event_id"]))
                stats["dead"] += 1
            else:
                c.execute("UPDATE outbox SET attempts=?, last_error=?, next_attempt=? WHERE event_id=?",
                          (attempts, json.dumps(errors), now + self.base_backoff_s * 2 ** attempts, r["event_id"]))
                stats["failed"] += 1

    def replay_dead_letters(self, consumer: str) -> int:
        """Re-deliver dead-lettered events to one consumer (after the bug is fixed). Inbox keeps it idempotent."""
        fn, _ = self.subs[consumer]
        n = 0
        for d in self.s.q("SELECT * FROM dead_letters WHERE consumer=? AND replayed=0", consumer):
            row = self.s.q1("SELECT * FROM events WHERE event_id=?", d["event_id"])
            Inbox(self.s, consumer).handle(row, fn)
            with self.s.tx() as c:
                c.execute("UPDATE dead_letters SET replayed=1 WHERE id=?", (d["id"],))
            n += 1
        return n

    def replay(self, consumer: str, tenant_id: str, fn, from_seq=0) -> int:
        """Rebuild a projection from the event log for a fresh consumer name (stable replay)."""
        n = 0
        for row in self.s.events(tenant_id, from_seq):
            n += Inbox(self.s, consumer).handle(row, fn)
        return n


class AggregateSequencer:
    """Out-of-order handling for consumers that need per-aggregate order: an event with aggregate_version v is
    applied only after v-1; early arrivals are parked; versions already applied are stale and ignored."""

    def __init__(self):
        self.applied: dict[str, int] = {}
        self.parked: dict[str, dict[int, dict]] = {}

    def offer(self, env: dict, apply) -> list[str]:
        agg, v = env["aggregate_id"], env.get("aggregate_version")
        if v is None:
            apply(env)
            return ["applied"]
        cur = self.applied.get(agg, 0)
        if v <= cur:
            return ["stale"]
        self.parked.setdefault(agg, {})[v] = env
        out = []
        while cur + 1 in self.parked.get(agg, {}):
            apply(self.parked[agg].pop(cur + 1))
            cur += 1
            out.append("applied")
        self.applied[agg] = cur
        return out or ["parked"]
