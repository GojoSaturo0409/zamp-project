"""Signed payment-gateway/bank webhooks: HMAC-SHA256 over `timestamp.body`, timestamp tolerance, replay guard.

Replay protection is durable: the event id becomes the ledger's idempotency key (payment_id), so a
replayed or re-delivered webhook can never create a second payment, even across restarts.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import date

from ..domain import CanonicalPayment
from ..money import Money
from .base import ConnectorError


class SignatureError(ConnectorError):
    pass


def sign(secret: bytes, ts: int, body: bytes) -> str:
    return hmac.new(secret, f"{ts}.".encode() + body, hashlib.sha256).hexdigest()


def verify(secret: bytes, headers: dict, body: bytes, tolerance_s=300, now=None, store=None) -> dict:
    """With `store`, a signature is accepted once: a byte-identical replay inside the tolerance window is refused
    at the signature layer (T6), not only by the ledger's idempotency."""
    try:
        ts = int(headers.get("X-Timestamp", ""))
    except ValueError:
        raise SignatureError("missing or bad timestamp") from None
    now = time.time() if now is None else now
    if abs(now - ts) > tolerance_s:
        raise SignatureError("timestamp outside tolerance (replay or clock skew)")
    expected = sign(secret, ts, body)
    if not hmac.compare_digest(expected, headers.get("X-Signature", "")):
        raise SignatureError("bad signature")
    if store is not None:
        with store.tx() as c:
            c.execute("DELETE FROM webhook_seen WHERE seen_at < ?", (now - 2 * tolerance_s,))
            if c.execute("SELECT 1 FROM webhook_seen WHERE signature=?", (expected,)).fetchone():
                raise SignatureError("replayed webhook (signature already seen)")
            c.execute("INSERT INTO webhook_seen(signature, seen_at) VALUES(?,?)", (expected, now))
    if len(body) > 1_000_000:
        raise ConnectorError("body too large")
    try:
        doc = json.loads(body)
    except ValueError:
        raise ConnectorError("body is not JSON") from None
    if not isinstance(doc, dict):
        raise ConnectorError("body must be an object")
    return doc


def to_payment(doc: dict, entity_id: str, account_id: str, source="gateway_webhook") -> CanonicalPayment:
    """Gateway 'payment.settled' / 'payment.reversed' event -> CanonicalPayment. Unknown types are refused."""
    try:
        etype, data = doc["type"], doc["data"]
        if etype not in ("payment.settled", "payment.pending"):
            raise ConnectorError(f"unsupported event type {etype}")
        ccy = str(data["currency"]).upper()
        m = Money.parse(str(data["amount"]), ccy)
        if m.minor <= 0:
            raise ConnectorError("settlement amount must be positive")
        return CanonicalPayment(source_ref=str(doc["id"]), account_id=account_id, entity_id=entity_id, currency=ccy,
                                amount_minor=m.minor, value_date=date.fromisoformat(str(data["value_date"])[:10]),
                                booking_date=None, status="booked" if etype == "payment.settled" else "pending",
                                payer_text=str(data.get("payer", ""))[:200], reference=str(data.get("utr", ""))[:64],
                                remittance=str(data.get("notes", ""))[:500], source=source)
    except (KeyError, TypeError, ValueError) as e:
        raise ConnectorError(f"malformed webhook: {e}") from None
