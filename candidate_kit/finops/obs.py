"""Observability: structured JSON logs, metrics (counters + latency histograms), trace/correlation ids."""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import time
import uuid
from collections import defaultdict

TRACE = contextvars.ContextVar("trace_id", default=None)
SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|(?i:api[_-]?key|secret|password|token)\s*[:=]\s*\S+)")


def redact(text: str) -> str:
    return SECRET_RE.sub("[REDACTED]", text)


class Metrics:
    def __init__(self):
        self.counters = defaultdict(float)
        self.timings = defaultdict(list)

    def inc(self, name, by=1.0):
        self.counters[name] += by

    def observe(self, name, seconds):
        self.timings[name].append(seconds)

    def snapshot(self) -> dict:
        def pct(xs, q):
            xs = sorted(xs)
            return round(xs[min(len(xs) - 1, int(q * len(xs)))], 4) if xs else None
        return {"counters": dict(self.counters),
                "latency": {k: {"n": len(v), "p50": pct(v, .5), "p95": pct(v, .95), "p99": pct(v, .99)}
                            for k, v in self.timings.items()}}


class Obs:
    def __init__(self, stream=None):
        self.metrics = Metrics()
        self.log = logging.getLogger("finops")
        if not self.log.handlers:
            h = logging.StreamHandler(stream or sys.stderr)
            h.setFormatter(logging.Formatter("%(message)s"))
            self.log.addHandler(h)
            self.log.setLevel(logging.WARNING)

    def event(self, name, level=logging.INFO, **fields):
        rec = {"ts": time.time(), "event": name, "trace_id": TRACE.get(), **fields}
        self.log.log(level, redact(json.dumps(rec, default=str)))

    def span(self, name):
        obs = self

        class _Span:
            def __enter__(self):
                self.t = time.perf_counter()
                self.tok = TRACE.set(TRACE.get() or uuid.uuid4().hex[:16])
                return self

            def __exit__(self, *exc):
                obs.metrics.observe(name, time.perf_counter() - self.t)
                if exc[0]:
                    obs.metrics.inc(f"{name}.errors")
                TRACE.reset(self.tok)
        return _Span()
