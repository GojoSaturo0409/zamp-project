"""Durable workflows: checkpointed steps, leases with fencing tokens, retries, resume after crash.

A step's output is committed with the step record; a resumed run skips completed steps. Steps that change
financial state must be idempotent on their own keys (the ledger's commit_plan is idempotent on decision_id),
so a crash between the state change and the checkpoint cannot apply money twice.

Leases: a worker owns a run until lease_until. Every checkpoint is conditional on the fencing token, so a
worker whose lease expired (GC pause, partition) cannot write over the new owner's progress.
"""

from __future__ import annotations

import json
import time
import uuid

from .domain import WorkflowLifecycle
from .store import Store


class LeaseLost(Exception):
    pass


class StepFailed(Exception):
    pass


class Workflow:
    name = "workflow"
    steps: list[str] = []
    max_attempts = 3

    def run_step(self, step: str, ctx: dict, inputs: dict) -> dict:
        return getattr(self, f"step_{step}")(ctx, inputs)


class Engine:
    def __init__(self, store: Store, workflows: dict, worker_id=None, lease_s=30.0, clock=time.time):
        self.s, self.workflows = store, workflows
        self.worker_id = worker_id or f"w-{uuid.uuid4().hex[:8]}"
        self.lease_s, self.clock = lease_s, clock

    def start(self, tenant, workflow, inputs, run_id=None) -> str:
        """Idempotent on run_id (e.g. derived from the batch / statement id): starting twice is one run."""
        run_id = run_id or f"run-{uuid.uuid4().hex}"
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self.s.tx() as c:
            c.execute("INSERT OR IGNORE INTO workflow_runs(run_id,tenant_id,workflow,status,input,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?)", (run_id, tenant, workflow, "pending", json.dumps(inputs), now, now))
        return run_id

    def _acquire(self, run_id) -> int | None:
        now = self.clock()
        with self.s.tx() as c:
            r = c.execute("SELECT * FROM workflow_runs WHERE run_id=?", (run_id,)).fetchone()
            if r is None or r["status"] == "completed":
                return None
            if r["lease_owner"] not in (None, self.worker_id) and r["lease_until"] > now:
                return None
            fencing = r["fencing"] + 1
            c.execute("UPDATE workflow_runs SET lease_owner=?, lease_until=?, fencing=?, status='running', attempts=attempts+1, "
                      "updated_at=? WHERE run_id=?", (self.worker_id, now + self.lease_s, fencing,
                                                      time.strftime("%Y-%m-%dT%H:%M:%SZ"), run_id))
            return fencing

    def _checkpoint(self, c, run_id, fencing, step, status, output=None, error=None):
        r = c.execute("SELECT fencing, lease_owner FROM workflow_runs WHERE run_id=?", (run_id,)).fetchone()
        if r["fencing"] != fencing or r["lease_owner"] != self.worker_id:
            raise LeaseLost(f"{self.worker_id} lost {run_id} (fencing {fencing} vs {r['fencing']})")
        c.execute("INSERT INTO workflow_steps(run_id,step,status,output,attempts,error,updated_at) VALUES(?,?,?,?,1,?,?) "
                  "ON CONFLICT(run_id, step) DO UPDATE SET status=excluded.status, output=excluded.output, "
                  "attempts=workflow_steps.attempts+1, error=excluded.error, updated_at=excluded.updated_at",
                  (run_id, step, status, json.dumps(output, default=str) if output is not None else None, error,
                   time.strftime("%Y-%m-%dT%H:%M:%SZ")))
        c.execute("UPDATE workflow_runs SET lease_until=? WHERE run_id=?", (self.clock() + self.lease_s, run_id))

    def run(self, run_id, ctx=None) -> str:
        """Drive a run to completion (or failure). Returns the final status, or 'busy' if another worker owns it."""
        fencing = self._acquire(run_id)
        if fencing is None:
            r = self.s.q1("SELECT status FROM workflow_runs WHERE run_id=?", run_id)
            return r["status"] if r and r["status"] == "completed" else "busy"
        r = self.s.q1("SELECT * FROM workflow_runs WHERE run_id=?", run_id)
        wf = self.workflows[r["workflow"]]
        inputs = {"_input": json.loads(r["input"]), "_tenant": r["tenant_id"], "_run_id": run_id}
        ctx = ctx if ctx is not None else {}

        def heartbeat():
            """Long steps call ctx['heartbeat']() to extend the lease; raises LeaseLost if another worker took over,
            so the step can stop before doing more side effects."""
            with self.s.tx() as c:
                r = c.execute("SELECT fencing, lease_owner FROM workflow_runs WHERE run_id=?", (run_id,)).fetchone()
                if r["fencing"] != fencing or r["lease_owner"] != self.worker_id:
                    raise LeaseLost(run_id)
                c.execute("UPDATE workflow_runs SET lease_until=? WHERE run_id=?", (self.clock() + self.lease_s, run_id))
        ctx["heartbeat"] = heartbeat
        for step in wf.steps:
            done = self.s.q1("SELECT status, output FROM workflow_steps WHERE run_id=? AND step=?", run_id, step)
            if done and done["status"] == "completed":
                inputs[step] = json.loads(done["output"]) if done["output"] else None
                continue
            attempts = done["attempts"] if done else 0
            while True:
                try:
                    out = wf.run_step(step, ctx, inputs)
                    with self.s.tx() as c:
                        self._checkpoint(c, run_id, fencing, step, "completed", out)
                    inputs[step] = out
                    break
                except LeaseLost:
                    raise
                except Exception as e:  # noqa: BLE001
                    attempts += 1
                    with self.s.tx() as c:
                        self._checkpoint(c, run_id, fencing, step, "failed", error=f"{type(e).__name__}: {e}")
                    if attempts >= wf.max_attempts:
                        with self.s.tx() as c:
                            c.execute("UPDATE workflow_runs SET status='failed', error=?, lease_owner=NULL WHERE run_id=?",
                                      (f"{step}: {e}", run_id))
                        return "failed"
        with self.s.tx() as c:
            r2 = c.execute("SELECT fencing FROM workflow_runs WHERE run_id=?", (run_id,)).fetchone()
            if r2["fencing"] != fencing:
                raise LeaseLost(run_id)
            WorkflowLifecycle.check("running", "completed")
            c.execute("UPDATE workflow_runs SET status='completed', lease_owner=NULL, updated_at=? WHERE run_id=?",
                      (time.strftime("%Y-%m-%dT%H:%M:%SZ"), run_id))
        return "completed"

    def recover(self) -> list[str]:
        """Pick up runs whose owner died (lease expired) or that failed transiently."""
        now = self.clock()
        out = []
        for r in self.s.q("SELECT run_id FROM workflow_runs WHERE status IN ('pending','running') AND lease_until<=?", now):
            out.append((r["run_id"], self.run(r["run_id"])))
        return out
