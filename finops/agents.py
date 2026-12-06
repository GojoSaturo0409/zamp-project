"""Agents get typed tools, never the database. The registry validates every argument and output,
checks the principal's scopes, enforces per-agent call budgets and deadlines, and audits each call.

Only proposals come out of an agent. `propose_allocation` stores nothing financial; the deterministic
ledger + policy decide. There is deliberately no tool that commits, posts or pays.

The investigator below is deterministic: for today's exception kinds, code does the job reliably. An LLM
narrator could be attached for unstructured evidence, behind the model gateway, but its text would only
be an explanation attached to a case, never an input to the ledger.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from .domain import AllocationLine, AllocationPlan
from .policy import Principal
from .skills import SkillRegistry

ID_RE = re.compile(r"^[A-Za-z0-9:_\-./#]{1,64}$")


class ToolError(Exception):
    pass


@dataclass(frozen=True)
class Tool:
    name: str
    params: dict              # name -> (type, required)
    scope: str
    fn: callable


class ToolRegistry:
    def __init__(self, platform):
        self.p = platform
        self.tools: dict[str, Tool] = {}
        self.calls: dict[str, int] = {}
        for t in [
            Tool("get_invoice", {"invoice_id": ("id", True)}, "read", self._get_invoice),
            Tool("get_customer", {"customer_id": ("id", True)}, "read", self._get_customer),
            Tool("get_payment", {"payment_id": ("id", True)}, "read", self._get_payment),
            Tool("search_evidence", {"text": ("str", True), "limit": ("int", False)}, "read", self._search),
            Tool("propose_allocation", {"payment_ids": ("ids", True), "invoice_ids": ("ids", True)}, "propose", self._propose),
            Tool("validate_allocation", {"payment_ids": ("ids", True), "invoice_ids": ("ids", True)}, "read", self._validate),
            Tool("create_exception", {"kind": ("id", True), "subject": ("str", True), "summary": ("str", True)}, "propose",
                 self._create_exception),
            Tool("request_approval", {"exception_id": ("id", True), "note": ("str", True)}, "propose", self._request_approval),
        ]:
            self.tools[t.name] = t

    def invoke(self, principal: Principal, name: str, args: dict, *, budget_calls=50, deadline=None):
        t = self.tools.get(name)
        if t is None:
            raise ToolError(f"unknown tool {name}")
        if t.scope not in principal.roles:
            raise PermissionError(f"{principal.id} lacks scope {t.scope} for {name}")
        if deadline is not None and time.time() > deadline:
            raise ToolError("deadline exceeded")
        # the budget lives in the database, so N worker processes share one count per principal (r10)
        with self.p.store.tx() as c:
            c.execute("INSERT OR IGNORE INTO tool_calls(principal, n) VALUES(?, 0)", (principal.id,))
            n = c.execute("SELECT n FROM tool_calls WHERE principal=?", (principal.id,)).fetchone()[0] + 1
            if n > budget_calls:
                raise ToolError("tool-call budget exceeded")
            c.execute("UPDATE tool_calls SET n=? WHERE principal=?", (n, principal.id))
        self.calls[principal.id] = n
        clean = self._validate_args(t, args)
        out = t.fn(principal.tenant_id, **clean)
        json.dumps(out, default=str)          # outputs must be plain data
        with self.p.store.tx() as c:
            self.p.store.audit(c, principal.tenant_id, principal.id, f"tool.{name}", None,
                               {"args": clean}, self.p.ledger.clock.iso())
        return out

    @staticmethod
    def _validate_args(t: Tool, args: dict) -> dict:
        if not isinstance(args, dict):
            raise ToolError("arguments must be an object")
        extra = set(args) - set(t.params)
        if extra:
            raise ToolError(f"unexpected arguments {sorted(extra)}")
        out = {}
        for k, (typ, req) in t.params.items():
            if k not in args:
                if req:
                    raise ToolError(f"missing {k}")
                continue
            v = args[k]
            if typ == "id" and not (isinstance(v, str) and ID_RE.match(v)):
                raise ToolError(f"{k} is not a valid id")
            if typ == "ids" and not (isinstance(v, list) and 0 < len(v) <= 12 and all(isinstance(x, str) and ID_RE.match(x) for x in v)):
                raise ToolError(f"{k} must be 1-12 valid ids")
            if typ == "str" and not (isinstance(v, str) and len(v) <= 500):
                raise ToolError(f"{k} must be a string <= 500 chars")
            if typ == "int" and not (isinstance(v, int) and not isinstance(v, bool) and 0 < v <= 50):
                raise ToolError(f"{k} must be an int 1..50")
            out[k] = v
        return out

    # ---- handlers (tenant-scoped by construction: every query filters on the principal's tenant) ----
    def _get_invoice(self, tenant, invoice_id):
        r = self.p.store.q1("SELECT invoice_id, customer_id, invoice_no, currency, amount_minor, issue_date, due_date, status "
                            "FROM invoices WHERE tenant_id=? AND invoice_id=?", tenant, invoice_id)
        if r is None:
            return None
        d = dict(r)
        d["open_minor"] = self.p.ledger.open_minor(tenant, invoice_id)
        d["state"] = self.p.ledger.invoice_state(tenant, invoice_id)
        return d

    def _get_customer(self, tenant, customer_id):
        r = self.p.store.q1("SELECT customer_id, legal_name, aliases FROM customers WHERE tenant_id=? AND customer_id=?",
                            tenant, customer_id)
        return dict(r) if r else None

    def _get_payment(self, tenant, payment_id):
        r = self.p.store.q1("SELECT payment_id, currency, amount_minor, value_date, status, payer_text, reference "
                            "FROM payments WHERE tenant_id=? AND payment_id=?", tenant, payment_id)
        if r is None:
            return None
        d = dict(r)
        d["unallocated_minor"] = self.p.ledger.unallocated_minor(tenant, payment_id)
        return d

    def _search(self, tenant, text, limit=10):
        needle = text.lower()
        out = []
        for r in self.p.store.q("SELECT document_id, name, content FROM documents WHERE tenant_id=? AND kind='email'", tenant):
            body = r["content"].decode("utf-8", "replace")
            if needle in body.lower():
                i = body.lower().index(needle)
                out.append({"document_id": r["document_id"], "snippet": body[max(0, i - 80): i + 120]})
            if len(out) >= limit:
                break
        return out

    def _validate(self, tenant, payment_ids, invoice_ids):
        plan, meta = self.p.recon.plan(tenant, payment_ids, invoice_ids, "exact", 0.0, [])
        if plan is None:
            return {"ok": False, "problems": [meta.get("problem")]}
        problems = []
        for ln in plan.lines:
            if self.p.ledger.unallocated_minor(tenant, ln.payment_id) < ln.pay_minor:
                problems.append(f"{ln.payment_id} lacks unallocated cash")
        for iid in invoice_ids:
            if self.p.ledger.invoice_state(tenant, iid) in ("settled", "cancelled"):
                problems.append(f"{iid} is not open")
        custs = {self.p.store.q1("SELECT customer_id FROM invoices WHERE tenant_id=? AND invoice_id=?", tenant, i)[0]
                 for i in invoice_ids}
        if len(custs) > 1:
            problems.append("invoices of several customers")
        if plan.adjustments:
            problems.append(f"needs adjustments {[(a.kind, a.amount_minor) for a in plan.adjustments]}")
        return {"ok": not problems, "problems": problems, "unapplied_minor": meta.get("unapplied_remainder_minor", 0)}

    def _propose(self, tenant, payment_ids, invoice_ids):
        v = self._validate(tenant, payment_ids, invoice_ids)
        return {"proposal": {"payment_ids": payment_ids, "invoice_ids": invoice_ids}, "validation": v,
                "committed": False}

    def _create_exception(self, tenant, kind, subject, summary):
        if kind not in ("agent_finding", "suspected_fraud", "data_quality"):
            raise ToolError("agents may only open agent_finding / suspected_fraud / data_quality cases")
        return {"exception_id": self.p.exceptions.open(tenant, kind, subject[:120], [], [], None, None, summary, [], None, 0.0)}

    def _request_approval(self, tenant, exception_id, note):
        row = self.p.store.q1("SELECT exception_id FROM exceptions WHERE tenant_id=? AND exception_id=?", tenant, exception_id)
        if row is None:
            raise ToolError("unknown exception")
        return {"requested": True, "exception_id": exception_id, "note": note}


class ExceptionInvestigator:
    """Narrow agent: works one exception with the skill selected for its kind, through tools only."""

    def __init__(self, tools: ToolRegistry, skills: SkillRegistry | None = None):
        self.tools, self.skills = tools, skills or SkillRegistry()

    def investigate(self, principal: Principal, exception_row) -> dict:
        skills = self.skills.select(exception_row["kind"])
        if not skills:
            return {"skill": None, "recommendation": "escalate", "reason": "no skill for this exception kind"}
        skill = skills[0]
        deadline = time.time() + 10
        call = lambda n, a: self.tools.invoke(principal, n, a, deadline=deadline)  # noqa: E731
        pays = json.loads(exception_row["payment_ids"] or "[]")
        if skill.name == "unapplied_cash_investigation" and pays:
            pay = call("get_payment", {"payment_id": pays[0]})
            ev = json.loads(exception_row["evidence"] or "[]")
            fitting = []
            for alt in ev:
                invs = alt.get("candidate", [])
                if invs:
                    v = call("validate_allocation", {"payment_ids": pays, "invoice_ids": invs})
                    if v["ok"] and v["unapplied_minor"] == 0:
                        fitting.append(invs)
            if len(fitting) == 1:
                prop = call("propose_allocation", {"payment_ids": pays, "invoice_ids": fitting[0]})
                return {"skill": f"{skill.name}@{skill.version}", "recommendation": "allocate", "proposal": prop,
                        "reason": "exactly one candidate fits the full amount with no adjustment"}
            return {"skill": f"{skill.name}@{skill.version}", "recommendation": "hold_unapplied",
                    "reason": f"{len(fitting)} candidates fit exactly; payer text {pay['payer_text']!r}"}
        return {"skill": f"{skill.name}@{skill.version}", "recommendation": "human_review",
                "reason": "procedure requires judgement on distinguishing evidence"}
