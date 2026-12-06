"""Domain objects that are not rows: state machines, allocation plans, journal entries, canonical payment.

Every state change goes through a transition table; an illegal transition is an error, not a no-op.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


class IllegalTransition(Exception):
    pass


class StateMachine:
    transitions: dict[str, set[str]] = {}

    @classmethod
    def check(cls, frm: str, to: str):
        if to not in cls.transitions.get(frm, set()):
            raise IllegalTransition(f"{cls.__name__}: {frm} -> {to} is not allowed")


class PaymentLifecycle(StateMachine):
    # pending -> booked (posted) -> reversed. A pending entry that never books is "expired" by not booking;
    # a reversal of a pending entry is just a cancellation.
    transitions = {"pending": {"booked", "reversed"}, "booked": {"reversed"}, "reversed": set()}


class ExceptionLifecycle(StateMachine):
    transitions = {"open": {"investigating", "resolved", "dismissed"},
                   "investigating": {"open", "resolved", "dismissed"},
                   "resolved": {"open"},          # reopened when new evidence contradicts the resolution
                   "dismissed": {"open"}}


class WorkflowLifecycle(StateMachine):
    transitions = {"pending": {"running"}, "running": {"running", "completed", "failed", "pending"},
                   "failed": {"pending"}, "completed": set()}


@dataclass(frozen=True)
class CanonicalPayment:
    """What every connector produces, whatever the source format (CSV, camt.053, webhook, API)."""
    source_ref: str                    # the source's own id (txn id, AcctSvcrRef, webhook event id)
    account_id: str
    entity_id: str
    currency: str
    amount_minor: int                  # signed: credits positive
    value_date: date
    booking_date: date | None
    status: str                        # pending | booked
    payer_text: str = ""
    reference: str = ""                # UTR / EndToEndId / structured creditor reference if any
    remittance: str = ""               # unstructured remittance text
    source: str = "unknown"

    def fingerprint(self) -> str | None:
        """Cross-source identity of the same money movement. Only a strong rail reference qualifies; without
        one, two sources' rows are *possible* duplicates for a human, never silently merged."""
        ref = "".join(ch for ch in self.reference if ch.isalnum()).upper()
        if len(ref) < 10:
            return None
        return f"{self.account_id}|{self.currency}|{self.amount_minor}|{ref}"


@dataclass(frozen=True)
class AllocationLine:
    payment_id: str
    invoice_id: str
    pay_minor: int
    inv_minor: int
    fx_rate: str | None = None         # invoice-currency -> payment-currency rate used, if they differ


@dataclass(frozen=True)
class AdjustmentLine:
    invoice_id: str
    kind: str                          # bank_fee | gateway_fee | tds | discount | fx_difference | write_off | credit_note | debit_note
    amount_minor: int                  # signed, invoice currency (negative reduces what the customer owes)
    reason: str


ADJUSTMENT_KINDS = {"bank_fee", "gateway_fee", "tds", "discount", "fx_difference", "write_off", "credit_note",
                    "debit_note", "deduction", "reversal_compensation"}


@dataclass
class AllocationPlan:
    """A proposed financial effect. Nothing here is committed until the ledger service accepts it."""
    decision_id: str
    lines: list[AllocationLine]
    adjustments: list[AdjustmentLine] = field(default_factory=list)
    confidence: float = 0.0
    explanation: str = ""
    evidence: list = field(default_factory=list)

    @property
    def payment_ids(self):
        return sorted({ln.payment_id for ln in self.lines})

    @property
    def invoice_ids(self):
        return sorted({ln.invoice_id for ln in self.lines} | {a.invoice_id for a in self.adjustments})


@dataclass(frozen=True)
class JournalLine:
    account: str
    debit_minor: int
    credit_minor: int
    currency: str


@dataclass
class JournalEntry:
    entry_id: str
    lines: list[JournalLine]
    memo: str

    def check_balanced(self):
        by_cur = {}
        for ln in self.lines:
            if ln.debit_minor < 0 or ln.credit_minor < 0 or (ln.debit_minor and ln.credit_minor):
                raise ValueError(f"bad journal line {ln}")
            d, c = by_cur.get(ln.currency, (0, 0))
            by_cur[ln.currency] = (d + ln.debit_minor, c + ln.credit_minor)
        bad = {k: v for k, v in by_cur.items() if v[0] != v[1]}
        if bad:
            raise ValueError(f"unbalanced journal entry {self.entry_id}: {bad}")
        return True
