"""Connector framework: every source becomes CanonicalPayment / invoice rows through an adapter.

Implemented (representative, tested): kit CSV files, ISO 20022 camt.053 statements, signed webhooks.
Not implemented: live bank APIs, ERPs, e-invoicing portals (the Connector contract is what they plug into).
"""
