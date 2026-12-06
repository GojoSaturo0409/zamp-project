"""Verified business memory: what we learn about customers, gated so it cannot be poisoned cheaply.

States: hypothesis -> verified -> retired (expired / contradicted). Rules:
  * model output and document claims only ever create or support a *hypothesis*;
  * promotion needs >= min_confirmations independent human/external confirmations and no live contradiction;
  * a contradiction from an equal-or-higher authority demotes a verified fact back to 'disputed';
  * facts are scoped to one tenant and one subject (customer); nothing generalises across customers;
  * every fact keeps its provenance, version and expiry. Only verified facts reach the engine.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

AUTHORITY = {"model": 1, "document": 2, "engine": 3, "external_confirmed": 6, "human_confirmed": 7}
PREDICATES = {"alias_of", "pays_in_batches", "deducts_contractually", "uses_intermediary", "third_party_payer_for"}


class MemoryService:
    def __init__(self, store, min_confirmations=2, ttl_days=365, clock=None):
        self.s, self.min_conf, self.ttl = store, min_confirmations, ttl_days
        self.clock = clock

    def _now(self):
        return self.clock.now() if self.clock else datetime.now(timezone.utc)

    def observe(self, tenant, subject, predicate, value, kind, source, by=None) -> dict:
        if predicate not in PREDICATES:
            raise ValueError(f"unknown predicate {predicate}")
        if kind not in AUTHORITY:
            raise ValueError(f"unknown evidence kind {kind}")
        # strong evidence kinds are bound to who confirms: a caller cannot simply declare its claim confirmed
        if kind == "human_confirmed" and not (by or "").startswith("human:"):
            raise PermissionError("human_confirmed evidence needs a human: principal")
        if kind == "external_confirmed" and not (by or "").startswith("integration:"):
            raise PermissionError("external_confirmed evidence needs an integration: principal")
        value = str(value).strip()
        if not value or len(value) > 200:
            raise ValueError("bad value")
        fid = hashlib.sha256(f"{subject}|{predicate}|{value}".encode()).hexdigest()[:16]
        now = self._now().isoformat()
        with self.s.tx() as c:
            # a conflicting verified fact for an exclusive predicate (alias_of: one alias -> one customer)
            if predicate == "alias_of":
                for other in c.execute("SELECT * FROM memory_facts WHERE tenant_id=? AND predicate='alias_of' AND value=? "
                                       "AND subject<>? AND status IN ('verified','hypothesis')", (tenant, value, subject)):
                    contra = json.loads(other["contradictions"]) + [{"source": source, "kind": kind, "at": now, "claims": subject}]
                    new_status = "disputed" if AUTHORITY[kind] >= 6 and other["status"] == "verified" else other["status"]
                    c.execute("UPDATE memory_facts SET contradictions=?, status=?, version=version+1, updated_at=? "
                              "WHERE tenant_id=? AND fact_id=?", (json.dumps(contra), new_status, now, tenant, other["fact_id"]))
            row = c.execute("SELECT * FROM memory_facts WHERE tenant_id=? AND fact_id=?", (tenant, fid)).fetchone()
            support = json.loads(row["support"]) if row else []
            if any(sp["source"] == source for sp in support):
                return {"fact_id": fid, "status": row["status"], "duplicate_source": True}
            support.append({"source": source, "kind": kind, "by": by, "at": now})
            contradictions = json.loads(row["contradictions"]) if row else []
            # independence = distinct confirmers, not distinct case ids (one person resolving two cases is one voice)
            strong = {sp["by"] or sp["source"] for sp in support if AUTHORITY[sp["kind"]] >= 6}
            status = row["status"] if row else "hypothesis"
            if status in ("hypothesis",) and len(strong) >= self.min_conf and not _live(contradictions):
                status = "verified"
            exp = (self._now() + timedelta(days=self.ttl)).isoformat()
            if row and AUTHORITY[kind] < 6:
                exp = row["expires_at"]           # weak evidence never keeps a fact alive
            if row:
                c.execute("UPDATE memory_facts SET support=?, status=?, version=version+1, expires_at=?, updated_at=? "
                          "WHERE tenant_id=? AND fact_id=?", (json.dumps(support), status, exp, now, tenant, fid))
            else:
                c.execute("INSERT INTO memory_facts VALUES(?,?,?,?,?,?,?,?,1,?,?,?)",
                          (tenant, fid, subject, predicate, value, status, json.dumps(support), "[]", exp, now, now))
            self.s.audit(c, tenant, by or source, "memory.observe", fid, {"predicate": predicate, "status": status,
                                                                          "kind": kind}, now)
        return {"fact_id": fid, "status": status}

    def retire(self, tenant, fact_id, by, reason):
        with self.s.tx() as c:
            c.execute("UPDATE memory_facts SET status='retired', version=version+1, updated_at=? WHERE tenant_id=? AND fact_id=?",
                      (self._now().isoformat(), tenant, fact_id))
            self.s.audit(c, tenant, by, "memory.retire", fact_id, {"reason": reason}, self._now().isoformat())

    def facts(self, tenant, subject=None, status="verified"):
        now = self._now().isoformat()
        rows = self.s.q("SELECT * FROM memory_facts WHERE tenant_id=? AND status=? AND (expires_at IS NULL OR expires_at>?)",
                        tenant, status, now)
        return [r for r in rows if subject is None or r["subject"] == subject]

    def verified_aliases(self, tenant) -> dict:
        out = {}
        for r in self.facts(tenant):
            if r["predicate"] == "alias_of":
                out.setdefault(r["subject"].split(":", 1)[-1], []).append(r["value"])
        return out


def _live(contradictions):
    return any(AUTHORITY.get(cn["kind"], 0) >= 6 for cn in contradictions)
