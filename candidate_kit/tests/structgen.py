"""Generator for payment structures the dev data does not show (Phase 4 / Phase 8 of the improvement mission).

Each world contains ONE structure plus four noise customers (tests/scenario.py). It records, like advgen.World:
    allowed            groups that may appear in matches (true settlements)
    forbidden_lines / forbidden_invoices   items that must never be in any match
    decidable          could a careful accountant name the true group from the evidence given?
    target             the true group of the structure (used only to *report* recall, never asserted)

Names, amounts and dates are drawn fresh per seed.
"""

import random
import zlib
from dataclasses import dataclass, field

from scenario import Scenario

FIRST = ["Halcyon", "Ironbark", "Juniper", "Kestrine", "Lumen", "Moraine", "Nimbus", "Obsidian", "Peregrine",
         "Quartzite", "Russet", "Sable", "Tamarind", "Ultramar", "Verdant"]
SECOND = ["Agro", "Polytech", "Pharma", "Logistics", "Textiles", "Foods", "Metals", "Packaging", "Motors", "Glass"]

STRUCTURES = ["split3_named", "split3_email", "split4_email", "m2m_email", "credit_note_email", "debit_note_email",
              "overpayment_email", "advance_po_email", "partial_open", "fx_split_two_dates", "gateway_fee_refund",
              "tds_plus_credit_note", "unidentified_two_customers"]


@dataclass
class SWorld:
    s: Scenario
    structure: str
    allowed: set = field(default_factory=set)
    forbidden_lines: set = field(default_factory=set)
    forbidden_invoices: set = field(default_factory=set)
    decidable: bool = True
    target: tuple | None = None
    name: str = ""


def _amt(rng, lo=40_000, hi=400_000):
    return round(rng.uniform(lo, hi), 2)


def build(structure: str, seed: int) -> SWorld:
    rng = random.Random(zlib.crc32(f"{structure}:{seed}".encode()))   # stable across processes
    s = Scenario(noise=4, seed=seed)
    w = SWorld(s, structure)
    first, second = rng.choice(FIRST), rng.choice(SECOND)
    legal, short = f"{first} {second} Pvt Ltd", f"{first} {second}".upper()
    cid = s.customer("T1", legal, short)
    due = rng.randint(20, 40)
    utr = lambda: "".join(str(rng.randint(0, 9)) for _ in range(12))  # noqa: E731
    sign = f"\nRegards,\nAccounts\n{legal}"

    def truth(lines, invs, decidable=True):
        g = (frozenset(lines), frozenset(invs))
        w.allowed.add(g)
        w.target = g if decidable else None
        w.decidable = decidable

    if structure in ("split3_named", "split3_email", "split4_email"):
        n = 4 if structure == "split4_email" else 3
        total = _amt(rng)
        inv = s.invoice("I001", cid, total, due)
        cuts = sorted(rng.sample(range(15, 85), n - 1))
        parts, prev = [], 0
        for c in cuts + [100]:
            parts.append(round(total * (c - prev) / 100, 2))
            prev = c
        parts[-1] = round(total - sum(parts[:-1]), 2)
        lines = []
        for k, p in enumerate(parts):
            lines.append(s.bank_line(f"B{k + 1:03d}", due - 2 + 7 * k, f"NEFT CR {short} {utr()}", p))
        if structure != "split3_named":
            amts = ", ".join(f"INR {p:,.2f}" for p in parts)
            s.email("m001.txt", due - 3, f"Dear team,\nWe will settle {s.invno(inv)} in {n} parts: {amts}. "
                    f"The first part is paid today.{sign}")
        truth(lines, [inv], decidable=structure != "split3_named")
        # a 3-part split with no document is plausible but not something an accountant would post blind
        if structure == "split3_named":
            w.allowed.add((frozenset(lines), frozenset([inv])))
    elif structure == "m2m_email":
        a = [_amt(rng, 30_000, 150_000) for _ in range(3)]
        invs = [s.invoice(f"I00{k + 1}", cid, x, due) for k, x in enumerate(a)]
        tot = round(sum(a), 2)
        p1 = round(tot * rng.uniform(0.35, 0.65), 2)
        p2 = round(tot - p1, 2)
        u1, u2 = utr(), utr()
        b1 = s.bank_line("B001", due, f"NEFT CR {short} {u1}", p1)
        b2 = s.bank_line("B002", due + 2, f"RTGS {short} {u2}", p2)
        refs = ", ".join(s.invno(i) for i in invs)
        s.email("m001.txt", due, f"Hello,\nInvoices {refs} (total INR {tot:,.2f}) are paid by two transfers: "
                f"INR {p1:,.2f} (UTR {u1}) and INR {p2:,.2f} (UTR {u2}).{sign}")
        truth([b1, b2], invs)
    elif structure in ("credit_note_email", "debit_note_email", "tds_plus_credit_note"):
        total = _amt(rng)
        inv = s.invoice("I001", cid, total, due)
        cn = round(total * rng.uniform(0.02, 0.08), 2)
        if structure == "credit_note_email":
            paid = round(total - cn, 2)
            body = (f"Paid {s.invno(inv)} today: invoice INR {total:,.2f} less your credit note CN-{rng.randint(10, 99)} "
                    f"of INR {cn:,.2f}, net INR {paid:,.2f}.")
        elif structure == "debit_note_email":
            paid = round(total + cn, 2)
            body = (f"Paid {s.invno(inv)} today: invoice INR {total:,.2f} plus debit note DN-{rng.randint(10, 99)} "
                    f"INR {cn:,.2f}, total INR {paid:,.2f}.")
        else:
            tds = round(total / 1.18 * 0.02, 2)
            paid = round(total - tds - cn, 2)
            body = (f"Paid {s.invno(inv)} today: INR {total:,.2f} less TDS INR {tds:,.2f} and less credit note "
                    f"INR {cn:,.2f}, net INR {paid:,.2f}.")
        b = s.bank_line("B001", due + 1, f"NEFT CR {short} {utr()}", paid)
        s.email("m001.txt", due + 1, "Dear Kestrel,\n" + body + sign)
        truth([b], [inv])
    elif structure == "overpayment_email":
        total = _amt(rng)
        inv = s.invoice("I001", cid, total, due)
        extra = round(rng.choice([5000, 10000, 25000]) + 0.0, 2)
        b = s.bank_line("B001", due + 1, f"NEFT CR {short} {utr()}", round(total + extra, 2))
        s.email("m001.txt", due + 1, f"Paid {s.invno(inv)} (INR {total:,.2f}) plus INR {extra:,.2f} extra, please "
                f"keep the excess as an advance against our next order. Total sent INR {total + extra:,.2f}.{sign}")
        truth([b], [inv])
    elif structure == "advance_po_email":
        total = _amt(rng)
        po = f"PO-{rng.randint(10000, 99999)}"
        inv = s.invoice("I001", cid, total, due, inv_date=due - 10, po=po)
        b = s.bank_line("B001", due - 22, f"NEFT CR {short} {utr()}", total)
        s.email("m001.txt", due - 22, f"Advance payment of INR {total:,.2f} against our {po} sent today, "
                f"ahead of your invoice.{sign}")
        truth([b], [inv])
    elif structure == "partial_open":
        total = _amt(rng)
        inv = s.invoice("I001", cid, total, due)
        part = round(total * rng.uniform(0.3, 0.6), 2)
        b = s.bank_line("B001", due + 1, f"NEFT CR {short} {utr()}", part)
        s.email("m001.txt", due + 1, f"Part payment of INR {part:,.2f} against {s.invno(inv)} today; balance "
                f"next month.{sign}")
        # a partial payment is not an exact settlement group: the line must not settle any other invoice
        other = s.invoice("I002", cid, part, due + 3)
        w.forbidden_invoices.add(other)
        w.allowed.add((frozenset([b]), frozenset([inv])))
        w.decidable = False
    elif structure == "fx_split_two_dates":
        usd = round(rng.uniform(2000, 9000), 2)
        inv = s.invoice("I001", cid, usd, due, currency="USD")
        s.fx_rate("USD", 83.0, drift=0.02)
        half = round(usd * rng.uniform(0.4, 0.6), 2)
        d1, d2 = due, due + rng.randint(5, 12)
        r1, r2 = 83.0 + 0.02 * d1, 83.0 + 0.02 * d2
        b1 = s.bank_line("B001", d1, f"SWIFT INW {short} {utr()}", round(half * r1 * 0.998, 2))
        b2 = s.bank_line("B002", d2, f"SWIFT INW {short} {utr()}", round((usd - half) * r2 * 0.998, 2))
        s.email("m001.txt", d1, f"Paying {s.invno(inv)} (USD {usd:,.2f}) in two remittances: USD {half:,.2f} "
                f"today and USD {usd - half:,.2f} next week.{sign}")
        truth([b1, b2], [inv])
    elif structure == "gateway_fee_refund":
        trade = f"{first}MART".upper()
        s.customers[-1]["notes"] = f"Pays online; trades as '{trade}' via Razorpay"
        a = [_amt(rng, 20_000, 90_000) for _ in range(2)]
        invs = [s.invoice(f"I00{k + 1}", cid, x, due) for k, x in enumerate(a)]
        gross = round(sum(a), 2)
        fee = round(gross * 0.02, 2)
        refund = round(rng.uniform(500, 3000), 2)
        net = round(gross - fee - refund, 2)
        b = s.bank_line("B001", due + 2, f"RZP/{utr()}/{trade}", net)
        refs = ", ".join(s.invno(i) for i in invs)
        s.email("m001.txt", due + 2, f"Settlement for {refs}: gross INR {gross:,.2f}, gateway fee INR {fee:,.2f}, "
                f"customer refund INR {refund:,.2f} deducted, net settled INR {net:,.2f}.{sign}")
        truth([b], invs)
    elif structure == "unidentified_two_customers":
        amt = float(rng.choice([59000, 70800, 88500, 118000]))
        s.customer("T2", f"{rng.choice(FIRST)} Ventures Pvt Ltd", "")
        i1 = s.invoice("I001", cid, amt, due)
        i2 = s.invoice("I002", "T2", amt, due)
        b = s.bank_line("B001", due + 1, f"BY CLG {rng.randint(10_000_000, 99_999_999)}", amt)
        w.forbidden_lines.add(b)
        w.forbidden_invoices |= {i1, i2}
        w.decidable = False
    else:
        raise ValueError(structure)
    for k in range(4):
        for j in range(2):
            w.allowed.add((frozenset([f"BN{k}{j}"]), frozenset([f"IN{k}{j}"])))
    w.name = f"{structure}:{seed}"
    return w


def violations(w: SWorld, result) -> list:
    out = []
    for g in result.matches:
        if g not in w.allowed:
            out.append(f"wrong match {sorted(g[0])}->{sorted(g[1])}")
        if g[0] & w.forbidden_lines:
            out.append(f"forbidden line matched {sorted(g[0] & w.forbidden_lines)}")
        if g[1] & w.forbidden_invoices:
            out.append(f"forbidden invoice matched {sorted(g[1] & w.forbidden_invoices)}")
    for k in (0, 1):
        used = [x for g in result.matches | result.reviews for x in g[k]]
        if len(used) != len(set(used)):
            out.append("an id appears in two groups")
    return out
