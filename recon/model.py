"""Typed records shared by every stage. Money is always integer paise."""

from dataclasses import dataclass, field
from datetime import date


@dataclass
class Customer:
    customer_id: str
    legal_name: str
    aliases: list[str] = field(default_factory=list)
    trading_names: list[str] = field(default_factory=list)
    notes: str = ""
    uses_gateway: bool = False


@dataclass
class Invoice:
    invoice_id: str
    customer_id: str
    invoice_no: str
    po_number: str
    description: str
    amount: int            # in the invoice currency, minor units (paise / cents)
    currency: str
    invoice_date: date
    due_date: date
    serial: int | None     # trailing number of invoice_no, e.g. KS/26-27/0412 -> 412
    invno_norm: str        # alphanumeric upper-case form of invoice_no
    po_norm: str


BANK_CUSTOMER = "customer"          # an incoming payment that may settle invoices
BANK_NON_CUSTOMER = "non_customer"  # interest, refunds, personal transfers, ...
BANK_REVERSED = "reversed"          # a credit later returned by a debit
BANK_REVERSAL = "reversal"          # the returning debit
BANK_DEBIT = "debit"
BANK_DUPLICATE = "duplicate"        # a repeated export of an earlier line


@dataclass
class BankLine:
    txn_id: str
    date: date
    description: str
    amount: int                        # paise, credits positive
    kind: str = BANK_CUSTOMER
    gateway: str | None = None
    utr_tokens: list[str] = field(default_factory=list)     # long digit runs (UTR / refs)
    digit_tokens: list[str] = field(default_factory=list)
    name_runs: list[list[str]] = field(default_factory=list)
    ref_invoices: dict = field(default_factory=dict)        # invoice_id -> "invno" | "serial" | "po" | "po_tail"
    identity: dict = field(default_factory=dict)            # customer_id -> "full" | "truncated"
    identity_ambiguous: bool = False
    named_stranger: bool = False      # names a company that is not one of our customers
    suspect: bool = False              # e.g. possibly reversed: never auto-match
    retry_of: str | None = None        # txn_id of the bounced credit this line re-sends
    intended_date: object = None       # date the payer first tried to pay (the bounced attempt's date)
    notes: list[str] = field(default_factory=list)


@dataclass(eq=False)
class Claim:
    """What a customer document says about a payment. Never a fact on its own."""
    source: str
    email_date: date | None
    customer_ids: set = field(default_factory=set)
    status: str = "none"               # paid | promised | none
    amount: int | None = None          # paise INR (or minor units of `currency`)
    amount_tolerance: int = 1
    currency: str = "INR"
    gross_amount: int | None = None    # invoice total quoted alongside a deduction
    pay_date: date | None = None
    utr: str | None = None
    invoice_ids: set = field(default_factory=set)      # validated references to this customer's invoices
    foreign_invoice_ids: set = field(default_factory=set)  # references to other customers' invoices
    hint_invoice_ids: set = field(default_factory=set)     # matched by "what was bought"
    deduction_explained: bool = False
    deduction_amounts: list = field(default_factory=list)   # figures stated next to discount/TDS/deduction words
    deduction_percents: list = field(default_factory=list)
    addition_amounts: list = field(default_factory=list)
    stated_amounts: list = field(default_factory=list)       # every INR figure marked as paid / to be paid
    stated_foreign: list = field(default_factory=list)       # (minor units, currency) for USD/EUR figures     # interest / penalty paid on top of the invoice
    deduction_currency: str = "INR"
    deduction_disputed: bool = False   # "damaged goods", "short supply": a unilateral claim, not an agreed deduction
    part: str | None = None            # "part" | "final"
    correction: bool = False
    superseded: bool = False
    extractor: str = "regex"           # regex | llm_text | llm_image
    raw_ref_tokens: list = field(default_factory=list)
    retracts_previous: bool = False
    language: str = "en"    # "please ignore our previous email"

    @property
    def refs(self) -> set:
        return self.invoice_ids | self.hint_invoice_ids


@dataclass
class Candidate:
    bank_ids: tuple
    invoice_ids: tuple
    customer_id: str | None
    fit: str                           # exact | fee | fx | gateway | declared
    contradicted: bool = False
    features: dict = field(default_factory=dict)   # structured evidence, recorded by the scorer (calibration)
    rivals: int = 0             # competing candidates on this group's scarcest resource (assigner)
    p_model: float = 0.0        # the competition-share probability before any calibration map
    group_payer: bool = False   # AL-13: a parent paying a listed batch across its subsidiaries
    documented: bool = False    # every credit equals a transfer amount the payer's emails state (AL-02/09/10)          # the payer's own document names other invoices for this money
    logit: float = 0.0
    p: float = 0.0
    evidence: list = field(default_factory=list)

    @property
    def key(self):
        return (frozenset(self.bank_ids), frozenset(self.invoice_ids))
