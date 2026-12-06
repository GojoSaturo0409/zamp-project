"""Composition root: wires store, services, policy, workflows. One object per tenant-agnostic process."""

from __future__ import annotations

from .agents import ToolRegistry
from .clock import Clock
from .connectors.kit_csv import KitFolder
from .exceptions import ExceptionService
from .ledger import LedgerService
from .memory import MemoryService
from .messaging import Dispatcher
from .obs import Obs
from .policy import PolicyConfig, PolicyEngine
from .reconciliation import ReconciliationService
from .store import Store
from .workflow import Engine, Workflow


class Platform:
    def __init__(self, db_path, policy: PolicyConfig | None = None, clock: Clock | None = None, worker_id=None,
                 lease_s=30.0):
        self.store = Store(db_path)
        self.obs = Obs()
        self.ledger = LedgerService(self.store, clock)
        self.memory = MemoryService(self.store)
        self.exceptions = ExceptionService(self.ledger, self.memory)
        self.policy = PolicyEngine(policy)
        self.recon = ReconciliationService(self.ledger, self.policy, self.exceptions, self.memory, self.obs)
        self.dispatcher = Dispatcher(self.store)
        self.tools = ToolRegistry(self)
        self.llm_registry: dict = {}
        self.workflows = {"reconcile_folder": ReconcileFolder(self)}
        self.engine = Engine(self.store, self.workflows, worker_id=worker_id, lease_s=lease_s)

    def register_llm(self, name: str, llm):
        """Model clients are process objects and cannot be stored. A workflow records only the NAME; any worker
        that resumes it looks the client up in its own registry (or runs without a model, and says so)."""
        self.llm_registry[name] = llm

    def reconcile_folder(self, tenant, folder, prices=None, llm=None, run_id=None, llm_name=None) -> dict:
        if llm is not None and llm_name is None:
            llm_name = "default"
        if llm is not None:
            self.register_llm(llm_name, llm)
        rid = self.engine.start(tenant, "reconcile_folder", {"folder": folder, "prices": prices or {},
                                                             "llm_name": llm_name}, run_id)
        status = self.engine.run(rid)
        out = {"run_id": rid, "status": status}
        for r in self.store.q("SELECT step, output FROM workflow_steps WHERE run_id=? AND status='completed'", rid):
            out[r["step"]] = r["output"]
        return out


class ReconcileFolder(Workflow):
    """ingest -> reconcile -> notify. Each step idempotent; the workflow is resumable after any crash."""
    name = "reconcile_folder"
    steps = ["ingest", "reconcile", "notify"]
    llm = None
    crash_after = None          # test hook: raise SystemExit after this step's side effects (before checkpoint)

    def __init__(self, platform):
        self.p = platform

    def step_ingest(self, ctx, inputs):
        out = KitFolder(inputs["_input"]["folder"]).ingest(self.p.ledger, inputs["_tenant"])
        self._maybe_crash("ingest")
        return out

    def step_reconcile(self, ctx, inputs):
        with self.p.obs.span("reconcile"):
            ctx["heartbeat"]()
            name = inputs["_input"].get("llm_name")
            llm = self.p.llm_registry.get(name) if name else self.llm
            out = self.p.recon.run(inputs["_tenant"], inputs["_input"].get("prices"), llm)
            if isinstance(out, dict):
                out = {**out, "llm": name if llm is not None else ("unavailable: " + name if name else "none")}
            ctx["heartbeat"]()
        self._maybe_crash("reconcile")
        return out

    def step_notify(self, ctx, inputs):
        return self.p.dispatcher.run_once()

    def _maybe_crash(self, step):
        if self.crash_after == step:
            raise SystemExit(f"simulated crash after {step}")
