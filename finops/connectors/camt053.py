"""ISO 20022 camt.053 (bank-to-customer statement) -> CanonicalPayment + StatementMeta.

Reads the fields reconciliation needs: Ntry/Amt@Ccy, CdtDbtInd, Sts (BOOK/PDNG/INFO), BookgDt, ValDt,
AcctSvcrRef, TxDtls/Refs/EndToEndId, RmtInf/Ustrd and Strd/CdtrRefInf/Ref, RltdPties/Dbtr/Nm, and the
OPBD/CLBD balances for continuity checks. Namespace-agnostic (camt.053.001.02 .. .13).

Safety: stdlib expat does not resolve external entities; we additionally refuse any DOCTYPE (no entity
expansion at all) and cap the input size.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import date

from ..domain import CanonicalPayment
from ..money import Money
from .base import ConnectorError, StatementMeta

MAX_BYTES = 50 * 1024 * 1024


def _strip(tag):
    return tag.rsplit("}", 1)[-1]


def _find(el, path):
    cur = [el]
    for part in path.split("/"):
        cur = [ch for c in cur for ch in c if _strip(ch.tag) == part]
        if not cur:
            return None
    return cur[0]


def _findall(el, name):
    return [x for x in el.iter() if _strip(x.tag) == name]


def _text(el, path, default=""):
    x = _find(el, path) if el is not None else None
    return (x.text or "").strip() if x is not None and x.text else default


def _date(el, path):
    t = _text(el, path + "/Dt") or _text(el, path + "/DtTm")[:10]
    return date.fromisoformat(t) if t else None


def parse(xml_bytes: bytes, entity_id: str, source="camt053"):
    if len(xml_bytes) > MAX_BYTES:
        raise ConnectorError("statement too large")
    head = xml_bytes[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in xml_bytes.upper():
        raise ConnectorError("DOCTYPE/ENTITY declarations are not accepted")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise ConnectorError(f"malformed camt.053: {e}") from None
    out = []
    for stmt in _findall(root, "Stmt"):
        acct = _text(stmt, "Acct/Id/IBAN") or _text(stmt, "Acct/Id/Othr/Id")
        ccy_acct = _text(stmt, "Acct/Ccy")
        if not acct:
            raise ConnectorError("statement without account id")
        bals = {}
        for b in [x for x in stmt if _strip(x.tag) == "Bal"]:
            code = _text(b, "Tp/CdOrPrtry/Cd")
            amt_el = _find(b, "Amt")
            if amt_el is None:
                continue
            m = Money.parse(amt_el.text, amt_el.get("Ccy") or ccy_acct).minor
            bals[code] = -m if _text(b, "CdtDbtInd") == "DBIT" else m
        payments, net = [], 0
        for k, n in enumerate([x for x in stmt if _strip(x.tag) == "Ntry"]):
            amt_el = _find(n, "Amt")
            if amt_el is None or not amt_el.get("Ccy"):
                raise ConnectorError(f"entry {k} without amount/currency")
            m = Money.parse(amt_el.text, amt_el.get("Ccy")).minor
            sign = {"CRDT": 1, "DBIT": -1}.get(_text(n, "CdtDbtInd"))
            if sign is None:
                raise ConnectorError(f"entry {k} without CdtDbtInd")
            if _text(n, "RvslInd").lower() == "true":
                sign = -sign            # a reversal entry flips the original direction
            status = _text(n, "Sts/Cd") or _text(n, "Sts")
            status = {"BOOK": "booked", "PDNG": "pending"}.get(status.upper(), "info")
            if status == "info":
                continue
            tx = _find(n, "NtryDtls/TxDtls")
            ref = _text(tx, "Refs/EndToEndId") if tx is not None else ""
            if ref.upper() in ("NOTPROVIDED", ""):
                ref = _text(tx, "Refs/TxId") if tx is not None else ""
            cref = ""
            rmt = ""
            if tx is not None:
                rmt = " ".join(x.text.strip() for x in _findall(tx, "Ustrd") if x.text)
                cr = [x.text.strip() for x in _findall(tx, "Ref") if x.text and _strip(x.tag) == "Ref"]
                cref = " ".join(cr)
            payer = _text(tx, "RltdPties/Dbtr/Nm") or _text(tx, "RltdPties/Dbtr/Pty/Nm") if tx is not None else ""
            svc = _text(n, "AcctSvcrRef") or f"{_text(stmt, 'Id')}#{k}"
            vd = _date(n, "ValDt") or _date(n, "BookgDt")
            if vd is None:
                raise ConnectorError(f"entry {k} without dates")
            if status == "booked":
                net += sign * m
            payments.append(CanonicalPayment(
                source_ref=svc, account_id=acct, entity_id=entity_id, currency=amt_el.get("Ccy"), amount_minor=sign * m,
                value_date=vd, booking_date=_date(n, "BookgDt"), status=status, payer_text=payer,
                reference=ref if ref else "", remittance=" ".join(t for t in (cref, rmt) if t), source=source))
        fr = _date(stmt, "FrToDt/FrDtTm") or (min((p.booking_date or p.value_date) for p in payments) if payments else None)
        to = _date(stmt, "FrToDt/ToDtTm") or (max((p.booking_date or p.value_date) for p in payments) if payments else None)
        meta = StatementMeta(acct, _text(stmt, "ElctrncSeqNb") or _text(stmt, "Id"), fr, to,
                             bals.get("OPBD", bals.get("PRCD")), bals.get("CLBD"), net)
        out.append((meta, payments))
    if not out:
        raise ConnectorError("no Stmt element")
    return out
