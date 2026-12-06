"""Exception management: structured cases with evidence, a recommended resolution, priority and history.

Resolving a case is a financial act: accepting a recommendation goes through the ledger (invariants,
idempotency, period locks) exactly like an autonomous commit, and the confirmed outcome feeds the
verified business memory. Nothing is 'resolved' by editing a status alone.
"""

from __future__ import annotations

import hashlib
import json
import math

from .domain import AllocationLine, AdjustmentLine, AllocationPlan, ExceptionLifecycle
from . import events as ev


def _id(kind, subject):
    return "ex:" + hashlib.sha256(f"{kind}|{subject}".encode()).hexdigest()[:16]


def priority(amount_minor, confidence, kind) -> float:
    """Money at stake x uncertainty, with floors for kinds that are risky whatever the amount."""
    base = math.log10(max(abs(amount_minor or 0), 100) / 100) * (1.2 - (confidence or 0))
    bump = {"possible_reversal": 2.0, "possible_duplicate": 1.5, "suspected_fraud": 5.0, "approval_required": 0.5}
    return round(base + bump.get(kind, 0.0), 3)


class ExceptionService:
    def __init__(self, ledger, memory=None):
        self.ledger, self.s, self.memory = ledger, ledger.s, memory

    def open(self, tenant, kind, subject, payment_ids, invoice_ids, amount_minor, currency, summary, evidence,
             plan: AllocationPlan | None, confidence) -> str:
        """Idempotent on (kind, subject): a rerun updates evidence but never duplicates the case or reopens a resolved one."""
        xid = _id(kind, subject)
        now = self.ledger.clock.iso()
        rec = json.dumps(_plan_json(plan)) if plan else None
        with self.s.tx() as c:
            row = c.execute("SELECT status FROM exceptions WHERE tenant_id=? AND exception_id=?", (tenant, xid)).fetchone()
            if row:
                if row["status"] in ("open", "investigating"):
                    c.execute("UPDATE exceptions SET evidence=?, recommendation=?, summary=?, updated_at=?, version=version+1 "
                              "WHERE tenant_id=? AND exception_id=?", (json.dumps(evidence, default=str), rec, summary, now,
                                                                      tenant, xid))
                return xid
            c.execute("INSERT INTO exceptions(tenant_id,exception_id,kind,status,priority,subject,payment_ids,invoice_ids,"
                      "amount_minor,currency,summary,evidence,recommendation,history,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (tenant, xid, kind, "open", priority(amount_minor, confidence, kind), subject, json.dumps(list(payment_ids)),
                       json.dumps(list(invoice_ids)), amount_minor, currency, summary, json.dumps(evidence, default=str), rec,
                       json.dumps([{"at": now, "event": "opened"}]), now, now))
            self.s.append_event(c, ev.make("ExceptionCreated", tenant, xid, {"exception_id": xid, "kind": kind,
                                                                             "subject": subject}, "exceptions",
                                           key_parts=(xid,)))
        return xid

    def queue(self, tenant, status=("open", "investigating"), limit=50):
        q = f"SELECT * FROM exceptions WHERE tenant_id=? AND status IN ({','.join('?' * len(status))}) " \
            "ORDER BY priority DESC, created_at LIMIT ?"
        return self.s.q(q, tenant, *status, limit)

    def _move(self, c, tenant, xid, to, note, by, expected_version=None):
        row = c.execute("SELECT * FROM exceptions WHERE tenant_id=? AND exception_id=?", (tenant, xid)).fetchone()
        if row is None:
            raise KeyError(xid)
        if expected_version is not None and row["version"] != expected_version:
            from .store import ConcurrencyConflict
            raise ConcurrencyConflict(f"{xid} changed (v{row['version']} != v{expected_version})")
        ExceptionLifecycle.check(row["status"], to)
        hist = json.loads(row["history"]) + [{"at": self.ledger.clock.iso(), "event": to, "by": by, "note": note}]
        c.execute("UPDATE exceptions SET status=?, history=?, updated_at=?, version=version+1, resolved_by=?, resolution=? "
                  "WHERE tenant_id=? AND exception_id=?", (to, json.dumps(hist), self.ledger.clock.iso(),
                                                           by if to in ("resolved", "dismissed") else row["resolved_by"],
                                                           note if to in ("resolved", "dismissed") else row["resolution"],
                                                           tenant, xid))
        return row

    def investigate(self, tenant, xid, by):
        with self.s.tx() as c:
            self._move(c, tenant, xid, "investigating", "picked up", by)

    def resolve(self, tenant, xid, by, action, plan: AllocationPlan | None = None, note="", expected_version=None,
                on_date=None, learn: dict | None = None) -> dict:
        """action: accept_recommendation | manual_plan | dismiss. `by` must be a human principal id.

        One transaction: the case's version and state are checked, the money is committed, invariants re-checked,
        the case moved and memory updated, or none of it happens. Accepting a recommendation requires the case
        version the reviewer saw, so a recommendation that changed after review cannot be committed by mistake."""
        if not by.startswith("human:"):
            raise PermissionError("only a human principal resolves exceptions")
        if action not in ("accept_recommendation", "manual_plan", "dismiss"):
            raise ValueError(f"unknown action {action}")
        if action == "accept_recommendation" and expected_version is None:
            raise ValueError("accepting a recommendation needs the case version that was reviewed")
        from .store import ConcurrencyConflict
        with self.s.tx() as c:
            row = c.execute("SELECT * FROM exceptions WHERE tenant_id=? AND exception_id=?", (tenant, xid)).fetchone()
            if row is None:
                raise KeyError(xid)
            if expected_version is not None and row["version"] != expected_version:
                raise ConcurrencyConflict(f"{xid} changed since review (v{row['version']} != v{expected_version})")
            if row["status"] not in ("open", "investigating"):
                raise ValueError(f"{xid} is {row['status']}; reopen it first")
            result = {}
            if action in ("accept_recommendation", "manual_plan"):
                if action == "accept_recommendation":
                    if not row["recommendation"]:
                        raise ValueError("no recommendation to accept")
                    plan = _plan_from_json(json.loads(row["recommendation"]))
                if plan is None:
                    raise ValueError("manual_plan needs a plan")
                when = on_date or self.ledger.clock.now().date()
                result = self.ledger.commit_plan(tenant, plan, by, when, {"outcome": "human", "exception": xid})
                bad = self.ledger.check_invariants(tenant)
                if bad:
                    raise AssertionError(f"ledger invariants broken after resolution: {bad}")
                for pid in plan.payment_ids:
                    left = self.ledger.unallocated_minor(tenant, pid)
                    if 0 < left:
                        result.setdefault("unapplied", {})[pid] = left
                if self.memory and learn:
                    self.memory.observe(tenant, learn["subject"], learn["predicate"], learn["value"], "human_confirmed",
                                        source=f"exception:{xid}", by=by)
            self._move(c, tenant, xid, "dismissed" if action == "dismiss" else "resolved", note or action, by)
            self.s.append_event(c, ev.make("ExceptionResolved", tenant, xid, {"exception_id": xid, "resolution": action},
                                           by, key_parts=(xid, row["version"])))
        for pid, left in result.get("unapplied", {}).items():     # remainder of an overpayment stays visible
            self.open(tenant, "unapplied_cash", f"payment:{pid}:remainder", [pid], [], left, None,
                      f"{left} minor units of {pid} remain unapplied after {xid}", [], None, 0.0)
        return result


def _plan_json(plan: AllocationPlan) -> dict:
    return {"decision_id": plan.decision_id, "confidence": plan.confidence, "explanation": plan.explanation,
            "lines": [ln.__dict__ for ln in plan.lines], "adjustments": [a.__dict__ for a in plan.adjustments]}


def _plan_from_json(d: dict) -> AllocationPlan:
    return AllocationPlan(d["decision_id"], [AllocationLine(**x) for x in d["lines"]],
                          [AdjustmentLine(**x) for x in d["adjustments"]], d.get("confidence", 0.0), d.get("explanation", ""))
