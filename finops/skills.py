"""Skills: versioned, declarative domain procedures, loaded only when their conditions match the case.

A skill is data, not a prompt dump: what it applies to, what it needs, which tools it may use, how its
result is validated, when it must fail or escalate. Only the selected skill's text goes to any agent.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Skill:
    name: str
    version: str
    description: str
    applies_to: frozenset                 # exception kinds
    required_inputs: tuple
    required_evidence: tuple
    procedure: tuple
    tools: frozenset
    validation: tuple
    fail_when: tuple
    escalate_when: tuple


SKILLS = [
    Skill("unapplied_cash_investigation", "1.2", "Find what an unmatched credit pays, or why it pays nothing.",
          frozenset({"unapplied_cash"}), ("payment_id",), ("bank line", "open invoices of candidate payers"),
          ("identify payer from description, aliases and verified memory",
           "list open invoices of that payer within the settlement window",
           "search documents mentioning the amount, UTR or payer",
           "propose the allocation only if exactly one combination fits the amount under a known fit rule",
           "otherwise recommend 'hold as unapplied cash' and list the candidates"),
          frozenset({"get_payment", "get_customer", "search_evidence", "get_invoice", "propose_allocation",
                     "validate_allocation"}),
          ("proposal passes validate_allocation", "proposal amount equals the credit"),
          ("more than one combination fits", "payer not identified"),
          ("amount above autonomous limit", "credit from a non-customer account")),
    Skill("ambiguous_allocation_review", "1.1", "Choose between competing allocations of one credit.",
          frozenset({"ambiguous_allocation", "approval_required"}), ("payment_ids", "invoice_ids"),
          ("competing candidates with probabilities", "documents citing either invoice"),
          ("list every competing candidate the engine scored", "find evidence that distinguishes them "
           "(reference, UTR, stated amount, date order)", "never break a tie by invoice order alone"),
          frozenset({"get_payment", "get_invoice", "search_evidence", "validate_allocation"}),
          ("chosen candidate has distinguishing evidence",), ("no distinguishing evidence",),
          ("evidence contradicts the bank record",)),
    Skill("reversal_investigation", "1.0", "Decide whether a credit was returned, and undo its allocation if so.",
          frozenset({"possible_reversal"}), ("payment_id",), ("debits sharing a reference or amount",),
          ("pair the credit with return debits by reference, then by amount net of charges",
           "if paired: reverse allocations via the ledger (compensating entries)", "watch for a retry"),
          frozenset({"get_payment", "search_evidence"}), ("pairing uses a shared reference",),
          ("several debits could pair",), ("reversal falls in a locked period",)),
    Skill("duplicate_detection", "1.0", "Same money imported twice vs. two genuine identical payments.",
          frozenset({"possible_duplicate"}), ("payment_id",), ("rail reference", "source of each row"),
          ("same rail reference -> same payment", "no reference -> ask the bank; never merge on description"),
          frozenset({"get_payment"}), ("merged rows share a rail reference",), (), ("no rail reference",)),
    Skill("fx_reconciliation", "1.0", "Foreign-currency invoice paid in INR.",
          frozenset({"unplannable_group"}), ("invoice_ids",), ("published rate for the value date",),
          ("convert at each credit's own value date", "difference within spread -> realised FX"),
          frozenset({"get_invoice", "get_payment"}), ("rate source recorded",), ("no rate within 1 day",),
          ("difference above spread",)),
]


class SkillRegistry:
    def __init__(self, skills=SKILLS):
        self.skills = {s.name: s for s in skills}

    def select(self, exception_kind: str) -> list[Skill]:
        return [s for s in self.skills.values() if exception_kind in s.applies_to]

    def prompt_section(self, skill: Skill) -> str:
        return (f"SKILL {skill.name} v{skill.version}: {skill.description}\nSteps:\n- " + "\n- ".join(skill.procedure) +
                "\nEscalate when: " + "; ".join(skill.escalate_when or ("never",)))
