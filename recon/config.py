"""Tunable policy for the reconciliation engine.

Everything a finance team might want to change without touching matching code lives here:
tolerances, windows, keyword lists, evidence weights and LLM limits. Nothing in this file
refers to a particular customer, invoice or bank line.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Tolerances:
    bank_fee_max_paise: int = 5_000          # bank transfers may arrive up to INR 50 short
    gateway_max_fraction: float = 0.025      # gateways keep up to 2.5%
    fx_spread_max_fraction: float = 0.005    # bank keeps up to 0.5% on FX conversion
    fx_rate_day_slack: int = 1               # rate of payment date +/- 1 day
    fx_upper_slack_fraction: float = 0.0005  # rounding headroom above the best rate
    lakh_claim_tolerance_paise: int = 50_000 # "0.52 lakh" is good to +/- INR 500
    max_explained_deduction_fraction: float = 0.20  # discounts/TDS stated in an email
    reversal_charge_fraction: float = 0.02   # a return may come back short by bank charges


@dataclass(frozen=True)
class Windows:
    before_due_days: int = 3                 # usual payment window: due-3 .. due+15
    after_due_days: int = 15
    candidate_lookback_days: int = 120       # invoices considered for a bank line
    advance_days: int = 3                    # payment may precede invoice date by this much
    split_max_days: int = 30
    reversal_max_days: int = 30
    claim_before_days: int = 4               # bank date relative to the claimed payment date
    claim_after_days: int = 10


@dataclass(frozen=True)
class Search:
    batch_max_invoices: int = 4
    split_max_lines: int = 3              # 3-part splits only via generate_named_splits (all parts named)
    max_subset_nodes: int = 20_000
    max_candidates_per_line: int = 40


@dataclass(frozen=True)
class Weights:
    """Log-odds contributions of each kind of evidence (see scorer.py)."""
    base: float = -3.0
    # identity
    ref_exact: float = 6.0            # bank description names exactly these invoices
    ref_partial: float = 2.0          # names some of them
    ref_conflict: float = -5.0        # names other open invoices of a different set
    name_full: float = 3.0
    name_truncated: float = 2.5
    name_ambiguous: float = 0.8
    name_conflict: float = -6.0
    claim_utr: float = 3.5
    claim_ref_exact: float = 3.0
    claim_ref_partial: float = 1.5
    claim_ref_conflict: float = -3.0
    claim_amount: float = 1.5
    claim_hint: float = 2.0
    claim_promise: float = 0.3
    claim_contradiction: float = -2.0
    unknown_payer: float = -2.5
    named_stranger: float = -2.5     # the line names a company that is none of our customers
    specific_amount_exact: float = 3.5     # exact match on an amount with paise / odd rupees
    # amount
    amount_exact: float = 3.0
    amount_fee: float = 1.5
    amount_fx: float = 2.0
    amount_gateway: float = 1.5
    amount_declared: float = 2.0
    # date
    in_window: float = 1.0
    late_base: float = -2.0
    late_per_week: float = -0.7
    late_cap: float = -4.0
    before_invoice: float = -4.0
    # shape
    extra_invoice_unsupported: float = -0.6
    extra_invoice_unsupported_exact: float = -0.3
    split_base: float = -1.0
    split_claim_marker: float = 2.0
    # a bank line that matches nothing in particular has this weight in the softmax
    null_option: float = 0.0


GATEWAY_TOKENS = ("PAYU", "RAZORPAY", "RZP", "CCAVENUE", "CCAV", "CASHFREE", "PAYTM",
                  "BILLDESK", "STRIPE", "PHONEPE", "JUSPAY", "INSTAMOJO", "EASEBUZZ")

# Bank-description words that are never part of a payer name.
DESCRIPTION_STOPWORDS = frozenset("""
NEFT RTGS IMPS UPI CR DR INWARD OUTWARD BY CLG PMT PAYMENT PAY BILL BILLS INV INVOICE INVOICES
REF REFNO NO SETL SETLMT SETTLEMENT TRF TRANSFER FROM TO TXN CREDIT CREDITED ACH ECS NACH SWIFT
FT INB MOB NET BANKING CHQ CHEQUE DEP DEPOSIT A AC ACCT ACCOUNT RTN RETURN RETURNED REV REVERSAL
MSG REMARKS FOR AGAINST ONLINE TT WIRE INWARDREMIT REMIT REMITTANCE FCY INR USD EUR
""".split()) | frozenset(GATEWAY_TOKENS)

# Credits that are not customer payments for invoices. Regexes on the upper-cased description.
NON_CUSTOMER_PATTERNS = (
    r"\bINT(EREST)?\.? ?(CREDIT|CR|PAID)\b", r"\bINTEREST\b", r"\bGST REFUND\b", r"\bTAX REFUND\b",
    r"\bIT REFUND\b", r"\bINCOME TAX\b", r"\bINSURANCE\b", r"\bREFUND\b", r"\bDEPOSIT RETURN\b",
    r"\bPERSONAL\b", r"\bSALARY\b", r"\bDIVIDEND\b", r"\bCASHBACK\b", r"\bLOAN\b", r"\bOWN A/?C\b",
    r"\bSWEEP\b", r"\bFD (PROCEEDS|CLOSURE|MATURITY)\b", r"\bREVERSAL OF CHARGES\b", r"\bCHARGES REV",
    r"\bCAPITAL\b", r"\bSUBSIDY\b", r"\bSB INT\b", r"\bINT PD\b", r"\bREDEMPTION\b", r"\bMF\b", r"\bFOLIO\b",
    r"\bSECURITY DEPOSIT\b", r"\bREFUNDABLE DEPOSIT\b", r"\bCASH DEP(?:OSIT)?\b",
)
# "TRF FROM <someone>" is a transfer from an individual unless <someone> is a known customer.
INDIVIDUAL_TRANSFER_PATTERN = r"^(TRF|TRANSFER|FT) FROM\b"

# Debit descriptions that mark a returned / bounced credit.
REVERSAL_PATTERNS = (r"\bRETURN", r"\bRTN\b", r"\bREVERS", r"\bBOUNCE", r"\bREJECT", r"\bINVALID A/?C",
                     r"\bACCT CLOSED", r"\bUNPAID\b", r"\bDISHONOU?R", r"\bRET\b", r"\bRECALL", r"\bA/?C CLOSED",
                     r"\bACCOUNT CLOSED", r"\bCHARGE ?BACK", r"\bCHBK\b")
# A gateway debit of this kind is netted out of the same gateway's next settlements.
GATEWAY_CLAWBACK_PATTERN = r"\b(CHARGE ?BACK|CHBK|REFUND|DISPUTE|CLAWBACK|ADJ(USTMENT)?)\b"

LEGAL_SUFFIXES = ("PRIVATE LIMITED", "PVT LTD", "PVT. LTD.", "PVT. LTD", "PVT LIMITED", "LIMITED", "LTD",
                  "LLP", "LLC", "INC", "SAS", "GMBH", "CORP", "CORPORATION", "CO", "COMPANY", "PLC", "SA", "AG",
                  "BV", "PTE", "PTY", "OPC")


@dataclass(frozen=True)
class LLMPolicy:
    image_model: str = "anthropic/claude-haiku-5.5"
    text_model: str = "anthropic/claude-haiku-5.5"
    max_spend_usd: float = 0.20          # our own cap, well under the harness's $0.50
    est_cost_per_image_usd: float = 0.0006
    est_cost_per_text_usd: float = 0.0004
    workers: int = 10
    deadline_s: float = 170.0            # stop waiting for LLM replies after this many seconds
    max_tokens_image: int = 450
    max_tokens_text: int = 350
    # The value of one extra correct match, relative to an LLM call, decides whether to call at all.
    min_value_ratio: float = 3.0


@dataclass(frozen=True)
class Config:
    tol: Tolerances = field(default_factory=Tolerances)
    win: Windows = field(default_factory=Windows)
    search: Search = field(default_factory=Search)
    w: Weights = field(default_factory=Weights)
    llm: LLMPolicy = field(default_factory=LLMPolicy)
    run_deadline_s: float = 270.0        # whole-run safety margin under the 300 s limit
