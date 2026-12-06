"""Event envelope, type registry with schema versions, and upcasters (old versions -> current).

Delivery is at-least-once everywhere: every consumer is idempotent (inbox), every producer derives
a deterministic idempotency key from the business fact, never from wall-clock or random state.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

CLASSIFICATIONS = ("public", "internal", "confidential", "restricted")


class EventSchemaError(ValueError):
    pass


@dataclass(frozen=True)
class EventType:
    name: str
    version: int                       # current schema version
    required: tuple                    # payload keys required at the current version
    classification: str = "confidential"


REGISTRY: dict[str, EventType] = {}
UPCASTERS: dict[tuple[str, int], callable] = {}   # (type, from_version) -> fn(payload) -> payload at from_version+1


def register(name, version, required, classification="confidential"):
    REGISTRY[name] = EventType(name, version, tuple(required), classification)


def upcaster(name, from_version):
    def deco(fn):
        UPCASTERS[(name, from_version)] = fn
        return fn
    return deco


for _n, _v, _r in [
    ("BankTransactionImported", 2, ("payment_id", "amount_minor", "currency", "value_date", "account_id", "status")),
    ("BankTransactionClassified", 1, ("payment_id", "kind")),
    ("PaymentReferenceExtracted", 1, ("payment_id", "reference")),
    ("CustomerIdentified", 1, ("payment_id", "customer_id")),
    ("InvoiceImported", 1, ("invoice_id", "customer_id", "amount_minor", "currency")),
    ("PaymentEvidenceReceived", 1, ("document_id", "sha256")),
    ("PaymentConfirmed", 1, ("payment_id",)),
    ("PaymentReversed", 1, ("payment_id", "reversal_id")),
    ("ReconciliationProposed", 1, ("decision_id", "payment_ids", "invoice_ids", "confidence")),
    ("ReconciliationConfirmed", 1, ("decision_id", "allocation_ids")),
    ("ReconciliationRejected", 1, ("decision_id", "reason")),
    ("InvoicePartiallySettled", 1, ("invoice_id", "open_minor")),
    ("InvoiceFullySettled", 1, ("invoice_id",)),
    ("CreditAdjustmentDetected", 1, ("invoice_id", "kind", "amount_minor")),
    ("AllocationReversed", 1, ("allocation_id", "reason")),
    ("ExceptionCreated", 1, ("exception_id", "kind")),
    ("ExceptionResolved", 1, ("exception_id", "resolution")),
    ("JournalEntryProposed", 1, ("entry_id", "lines")),
    ("JournalEntryPosted", 1, ("entry_id",)),
]:
    register(_n, _v, _r)


@upcaster("BankTransactionImported", 1)
def _bti_v1_to_v2(p):
    """v1 had a single 'date' and no posting status; v2 splits value/booking date and adds status."""
    p = dict(p)
    d = p.pop("date", None)
    p.setdefault("value_date", d)
    p.setdefault("booking_date", d)
    p.setdefault("status", "booked")
    return p


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def idempotency_key(*parts) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Envelope:
    event_type: str
    tenant_id: str
    aggregate_id: str
    payload: dict
    source: str
    idempotency_key: str
    schema_version: int
    occurred_at: str
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    recorded_at: str = field(default_factory=_now)
    correlation_id: str | None = None
    causation_id: str | None = None
    aggregate_version: int | None = None
    classification: str = "confidential"

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def make(event_type, tenant_id, aggregate_id, payload, source, *, key_parts=None, occurred_at=None,
         correlation_id=None, causation_id=None, aggregate_version=None) -> Envelope:
    et = REGISTRY.get(event_type)
    if et is None:
        raise EventSchemaError(f"unknown event type {event_type}")
    env = Envelope(event_type=event_type, tenant_id=tenant_id, aggregate_id=aggregate_id, payload=dict(payload),
                   source=source, schema_version=et.version, occurred_at=occurred_at or _now(),
                   idempotency_key=idempotency_key(tenant_id, event_type, *(key_parts or (aggregate_id,))),
                   correlation_id=correlation_id, causation_id=causation_id, aggregate_version=aggregate_version,
                   classification=et.classification)
    validate(env)
    return env


def validate(env: Envelope):
    et = REGISTRY.get(env.event_type)
    if et is None:
        raise EventSchemaError(f"unknown event type {env.event_type!r}")
    if not env.tenant_id or not env.aggregate_id or not env.idempotency_key:
        raise EventSchemaError("tenant_id, aggregate_id and idempotency_key are required")
    if env.classification not in CLASSIFICATIONS:
        raise EventSchemaError(f"bad classification {env.classification!r}")
    if not isinstance(env.payload, dict):
        raise EventSchemaError("payload must be an object")
    if env.schema_version > et.version:
        raise EventSchemaError(f"{env.event_type} v{env.schema_version} is newer than this reader (v{et.version})")
    if env.schema_version == et.version:
        missing = [k for k in et.required if k not in env.payload]
        if missing:
            raise EventSchemaError(f"{env.event_type} missing {missing}")
    try:
        datetime.fromisoformat(env.occurred_at)
    except (TypeError, ValueError):
        raise EventSchemaError("occurred_at must be ISO-8601") from None


def upcast(event_type: str, version: int, payload: dict) -> tuple[int, dict]:
    """Bring a stored payload to the reader's current version. A missing upcaster is a hard error."""
    et = REGISTRY[event_type]
    while version < et.version:
        fn = UPCASTERS.get((event_type, version))
        if fn is None:
            raise EventSchemaError(f"no upcaster for {event_type} v{version}")
        payload, version = fn(payload), version + 1
    missing = [k for k in et.required if k not in payload]
    if missing:
        raise EventSchemaError(f"{event_type} after upcast missing {missing}")
    return version, payload


def from_json(text: str) -> Envelope:
    try:
        d = json.loads(text)
        env = Envelope(**d)
    except (TypeError, ValueError) as e:
        raise EventSchemaError(f"malformed envelope: {e}") from None
    validate(env)
    return env
