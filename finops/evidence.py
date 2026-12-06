"""Evidence with field-level provenance, and resolution of conflicting values.

Fact kinds rank how much a value may be trusted. A statement in an email is a CLAIM; a promise is not
a payment; a payment advice is not proof funds arrived; a bank credit is not proof which invoice it paid.
Resolution weighs source quality, corroboration and contradiction - never "latest wins" on its own.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum


class FactKind(IntEnum):          # higher = more authoritative
    LLM_CLAIM = 1                 # a model read it from an untrusted document
    DOCUMENT_CLAIM = 2            # deterministic parse of an untrusted document (email text, advice)
    INFERENCE = 3                 # probabilistic, from the engine
    DERIVED = 4                   # deterministic computation over source facts
    SOURCE = 5                    # a system-of-record row (bank feed, ERP invoice)
    EXTERNAL_CONFIRMED = 6        # confirmed by an external system (bank API status, gateway settlement report)
    HUMAN_CONFIRMED = 7           # an authorised human confirmed it


@dataclass(frozen=True)
class Provenance:
    source: str                   # e.g. "bank.csv", "remittances/msg_0035.txt", "camt053:STMT-1"
    document_id: str | None = None
    location: str | None = None   # page / line / xpath
    original_text: str | None = None
    method: str = "regex"         # regex | parser | llm_image | llm_text | engine | human | api
    model: str | None = None
    prompt_version: str | None = None
    extracted_at: str | None = None


@dataclass
class Fact:
    subject: str                  # e.g. "payment:B0012"
    field: str                    # e.g. "invoice_ref"
    value: object
    kind: FactKind
    provenance: Provenance
    confidence: float = 1.0
    validation: str = "unvalidated"   # unvalidated | valid | invalid
    superseded_by: str | None = None
    at: str | None = None             # when the statement was made (email date etc.)


@dataclass
class Resolution:
    value: object
    status: str                   # agreed | resolved | conflicted | unsupported
    supporting: list = field(default_factory=list)
    contradicting: list = field(default_factory=list)
    rationale: str = ""


def resolve(facts: list[Fact]) -> Resolution:
    """Pick a value for one (subject, field). Rules, in order:
    1. invalid or superseded facts do not vote (a correction supersedes; recency alone does not);
    2. the highest authority tier present decides if it agrees with itself;
    3. within a tier, independent corroboration (distinct sources) beats a single statement;
    4. disagreement inside the deciding tier with no corroboration margin -> conflicted (a human decides).
    LLM claims alone never resolve above 'unsupported' for financial fields."""
    live = [f for f in facts if f.validation != "invalid" and not f.superseded_by]
    if not live:
        return Resolution(None, "unsupported", rationale="no valid evidence")
    top = max(f.kind for f in live)
    tier = [f for f in live if f.kind == top]
    votes: dict = {}
    for f in tier:
        votes.setdefault(repr(f.value), {"value": f.value, "sources": set(), "facts": []})
        votes[repr(f.value)]["sources"].add(f.provenance.document_id or f.provenance.source)
        votes[repr(f.value)]["facts"].append(f)
    ranked = sorted(votes.values(), key=lambda v: -len(v["sources"]))
    best = ranked[0]
    others = [f for v in ranked[1:] for f in v["facts"]] + [f for f in live if f.kind < top and repr(f.value) != repr(best["value"])]
    if top == FactKind.LLM_CLAIM:
        return Resolution(best["value"], "unsupported", best["facts"], others,
                          "only model-extracted claims; needs deterministic or human corroboration")
    if len(ranked) == 1:
        return Resolution(best["value"], "agreed" if not others else "resolved", best["facts"], others,
                          f"tier {top.name} unanimous" + (f"; overrides {len(others)} lower-tier claims" if others else ""))
    if len(best["sources"]) >= 2 * len(ranked[1]["sources"]):
        return Resolution(best["value"], "resolved", best["facts"], others,
                          f"{len(best['sources'])} independent sources vs {len(ranked[1]['sources'])}")
    return Resolution(None, "conflicted", best["facts"], others, f"tier {top.name} disagrees with itself")
