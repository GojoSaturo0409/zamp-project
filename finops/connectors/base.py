"""Connector contract, retry policy, and feed-completeness checks (gaps, overlaps, balance continuity)."""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from datetime import date, timedelta


class ConnectorError(Exception):
    retryable = False


class TransientError(ConnectorError):
    retryable = True


class AuthExpired(ConnectorError):
    retryable = True                   # refresh credentials, then retry


class RateLimited(TransientError):
    def __init__(self, retry_after_s=1.0):
        super().__init__(f"rate limited, retry after {retry_after_s}s")
        self.retry_after_s = retry_after_s


@dataclass
class RetryPolicy:
    max_attempts: int = 5
    base_s: float = 0.2
    cap_s: float = 10.0
    sleep = staticmethod(time.sleep)

    def call(self, fn, on_auth_expired=None):
        for attempt in range(1, self.max_attempts + 1):
            try:
                return fn()
            except AuthExpired:
                if on_auth_expired is None or attempt == self.max_attempts:
                    raise
                on_auth_expired()
            except RateLimited as e:
                if attempt == self.max_attempts:
                    raise
                self.sleep(e.retry_after_s)
            except TransientError:
                if attempt == self.max_attempts:
                    raise
                self.sleep(min(self.cap_s, self.base_s * 2 ** attempt) * random.uniform(0.5, 1.0))


class Connector:
    """Adapters implement fetch(); the framework handles idempotent ingestion through the ledger service."""
    name = "connector"

    def health(self) -> dict:
        return {"connector": self.name, "ok": True}

    def fetch(self):
        raise NotImplementedError


@dataclass
class StatementMeta:
    account_id: str
    seq: str | None
    from_date: date
    to_date: date
    opening_minor: int | None
    closing_minor: int | None
    entries_net_minor: int          # booked entries only


def coverage_problems(prev: StatementMeta | None, cur: StatementMeta) -> list[str]:
    """Feed completeness: each statement's own arithmetic, then continuity with the previous statement."""
    out = []
    if cur.opening_minor is not None and cur.closing_minor is not None:
        if cur.opening_minor + cur.entries_net_minor != cur.closing_minor:
            out.append(f"{cur.account_id}: opening {cur.opening_minor} + entries {cur.entries_net_minor} != closing "
                       f"{cur.closing_minor} (missing or duplicated entries)")
    if prev is not None:
        if cur.from_date > prev.to_date + timedelta(days=1):
            out.append(f"{cur.account_id}: gap {prev.to_date + timedelta(days=1)}..{cur.from_date - timedelta(days=1)}")
        if cur.from_date <= prev.to_date:
            out.append(f"{cur.account_id}: overlap {cur.from_date}..{prev.to_date} (reissued or overlapping statement)")
        if prev.closing_minor is not None and cur.opening_minor is not None and prev.closing_minor != cur.opening_minor:
            out.append(f"{cur.account_id}: opening {cur.opening_minor} != previous closing {prev.closing_minor}")
    return out
