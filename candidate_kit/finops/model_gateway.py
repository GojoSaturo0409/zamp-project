"""Provider-independent model gateway: routes, fallback, circuit breakers, cache, deadlines and a budget
shared by every worker (reserved in the database, so N processes cannot each spend the whole budget).

The platform must work with every provider down: callers treat `None` as "no model reading available"
and fall back to the deterministic path. Model output is untrusted text; it never reaches the ledger
without going through the same deterministic parsers and validators as any other document.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field


class BudgetExhausted(Exception):
    pass


@dataclass
class Route:
    task: str
    chain: list                        # [(provider_name, model, prompt_version)], tried in order
    est_cost_usd: float = 0.001
    timeout_s: float = 30.0


@dataclass
class Breaker:
    threshold: int = 3
    cooldown_s: float = 30.0
    failures: int = 0
    opened_at: float = 0.0

    def allow(self, now) -> bool:
        return self.failures < self.threshold or now - self.opened_at >= self.cooldown_s

    def record(self, ok: bool, now):
        if ok:
            self.failures, self.opened_at = 0, 0.0
        else:
            self.failures += 1
            if self.failures >= self.threshold:
                self.opened_at = now


@dataclass
class CallRecord:
    task: str
    provider: str
    model: str
    prompt_version: str
    ok: bool
    latency_s: float
    cost_usd: float
    error: str = ""
    cached: bool = False


class SharedBudget:
    """Budget ledger in the store: reserve before calling (BEGIN IMMEDIATE), settle after."""

    def __init__(self, store, scope: str, limit_usd: float):
        self.s, self.scope = store, scope
        with store.tx() as c:
            c.execute("INSERT OR IGNORE INTO llm_budget(scope, limit_usd) VALUES(?,?)", (scope, limit_usd))

    def reserve(self, usd: float) -> bool:
        with self.s.tx() as c:
            r = c.execute("SELECT * FROM llm_budget WHERE scope=?", (self.scope,)).fetchone()
            if r["spent_usd"] + r["reserved_usd"] + usd > r["limit_usd"]:
                return False
            c.execute("UPDATE llm_budget SET reserved_usd=reserved_usd+? WHERE scope=?", (usd, self.scope))
            return True

    def settle(self, reserved: float, actual: float):
        with self.s.tx() as c:
            c.execute("UPDATE llm_budget SET reserved_usd=MAX(0, reserved_usd-?), spent_usd=spent_usd+? WHERE scope=?",
                      (reserved, actual, self.scope))

    def state(self):
        r = self.s.q1("SELECT * FROM llm_budget WHERE scope=?", self.scope)
        return dict(r)


class ModelGateway:
    def __init__(self, providers: dict, routes: dict, budget: SharedBudget, clock=time.time, cache: dict | None = None):
        self.providers, self.routes, self.budget, self.clock = providers, routes, budget, clock
        self.breakers = {name: Breaker() for name in providers}
        self.cache = cache if cache is not None else {}
        self.records: list[CallRecord] = []
        self._lock = threading.Lock()
        self._provider_locks: dict = {}

    def complete(self, task: str, prompt: str, *, system=None, images=None, deadline=None) -> str | None:
        route = self.routes[task]
        for provider_name, model, pv in route.chain:
            key = hashlib.sha256(json.dumps([model, pv, system, prompt, images]).encode()).hexdigest()
            if key in self.cache:
                self._rec(CallRecord(task, provider_name, model, pv, True, 0.0, 0.0, cached=True))
                return self.cache[key]
            now = self.clock()
            if deadline is not None and now >= deadline:
                return None
            br = self.breakers[provider_name]
            if not br.allow(now):
                continue
            if not self.budget.reserve(route.est_cost_usd):
                raise BudgetExhausted(f"{task}: shared budget exhausted")
            provider = self.providers[provider_name]
            t0 = self.clock()
            try:
                out, cost = self._call(provider_name, provider, prompt, model, system, images)
                self.budget.settle(route.est_cost_usd, cost)
                if not isinstance(out, str) or not out.strip():
                    raise ValueError("empty or non-text output")
                br.record(True, self.clock())
                self._rec(CallRecord(task, provider_name, model, pv, True, self.clock() - t0, cost))
                self.cache[key] = out
                return out
            except BudgetExhausted:
                raise
            except Exception as e:  # noqa: BLE001 - every provider failure falls through to the next route
                self.budget.settle(route.est_cost_usd, 0.0)
                br.record(False, self.clock())
                self._rec(CallRecord(task, provider_name, model, pv, False, self.clock() - t0, 0.0, f"{type(e).__name__}: {e}"))
        return None

    def _call(self, name, provider, prompt, model, system, images):
        """Metered providers report each call's cost. For unmetered ones (cost only visible as a running total)
        the call is serialised so the before/after delta belongs to this call alone; measuring the delta while
        other threads spend would charge one call for another's cost (found by test, fixed here)."""
        if hasattr(provider, "complete_metered"):
            return provider.complete_metered(prompt, model=model, system=system, images=images)
        with self._provider_locks.setdefault(name, threading.Lock()):
            before = getattr(provider, "spent_usd", 0.0)
            out = provider.complete(prompt, model=model, system=system, images=images)
            return out, max(0.0, getattr(provider, "spent_usd", 0.0) - before)

    def _rec(self, r):
        with self._lock:
            self.records.append(r)

    def stats(self) -> dict:
        by = {}
        for r in self.records:
            k = f"{r.provider}/{r.model}/{r.prompt_version}"
            d = by.setdefault(k, {"calls": 0, "ok": 0, "cached": 0, "cost_usd": 0.0, "latency_s": []})
            d["calls"] += 1
            d["ok"] += r.ok
            d["cached"] += r.cached
            d["cost_usd"] += r.cost_usd
            d["latency_s"].append(r.latency_s)
        for d in by.values():
            lat = sorted(d.pop("latency_s"))
            d["p95_latency_s"] = lat[int(0.95 * (len(lat) - 1))] if lat else 0.0
        return by


class KitLLMAdapter:
    """Lets the unchanged recon engine (which expects llm.complete(...) and .spent_usd) use the gateway, so the
    engine inherits fallback, breakers and the shared budget without knowing about them."""

    def __init__(self, gateway: ModelGateway, image_task="transcribe_image", text_task="read_email"):
        self.g, self.image_task, self.text_task = gateway, image_task, text_task

    @property
    def spent_usd(self):
        return self.g.budget.state()["spent_usd"]

    def complete(self, prompt, model=None, max_tokens=512, system=None, json_mode=False, temperature=0.0, images=None):
        out = self.g.complete(self.image_task if images else self.text_task, prompt, system=system, images=images)
        if out is None:
            raise RuntimeError("no model available")
        return out
