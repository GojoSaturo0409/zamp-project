"""Synthetic dataset generator with ground truth, for scale, timing and generalisation checks.

    python tools/synth.py OUT_DIR [--scale 19] [--seed 1]

Writes the same files as data/ plus answers.json. Customers, names, amounts, numbering and
dates are all generated (nothing is copied from dev). Behaviours: exact, bank fee, gateway
(trading name), FX, batch, split, bounce (+retry), non-customer credits, anonymous credits
explained by emails or scans, wrong references in emails, promises, retainers, and noise.
"""

import argparse
import csv
import json
import os
import random
from datetime import date, timedelta

WORDS_A = ["Aster", "Basalt", "Cedar", "Dune", "Falcon", "Garnet", "Harbor", "Indigo", "Juniper", "Kestrel", "Lumen",
           "Maple", "Nimbus", "Onyx", "Pioneer", "Quartz", "Raven", "Sable", "Teak", "Umber", "Vertex", "Willow",
           "Zephyr", "Saffron", "Coral", "Summit", "Orchid", "Granite", "Meridian", "Banyan"]
WORDS_B = ["Foods", "Motors", "Pharma", "Textiles", "Logistics", "Software", "Infra", "Chemicals", "Packaging",
           "Healthcare", "Electronics", "Agro", "Hospitality", "Engineering", "Traders"]
SUFFIX = ["Pvt Ltd", "Private Limited", "LLP", "Ltd"]
SERVICES = ["Pallet hire", "DG set rental", "Forklift rental", "IT support", "Cold-chain storage", "Labour supply",
            "Packaging material supply", "Security services"]
CITIES = ["Pune", "Nagpur", "Vapi", "Kolkata", "Chennai", "Indore", "Gurugram", "Surat"]
MONTHS = ["Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
GATEWAYS = [("RZP/{u}/{t}", "Razorpay"), ("PAYU*{t}", "PayU"), ("CASHFREE SETL {t}", "Cashfree")]


def generate(out, scale=19, seed=1):
    rng = random.Random(seed)
    start = date(2027, 1, 1)
    n_cust = 40 * scale // 6
    customers, invoices, bank, emails, scans, truth = [], [], [], [], [], []
    names_used = set()
    serial = [1000]
    txn = [0]

    def new_txn():
        txn[0] += 1
        return f"T{txn[0]:05d}"

    def utr():
        return str(rng.randint(10 ** 11, 10 ** 12 - 1))

    def day(k):
        return (start + timedelta(days=k)).isoformat()

    fx = []
    for k in range(-30, 260):
        fx.append({"date": day(k), "currency": "USD", "inr_per_unit": f"{84 + 2 * rng.random():.4f}"})
        fx.append({"date": day(k), "currency": "EUR", "inr_per_unit": f"{91 + 2 * rng.random():.4f}"})
    fx_map = {(r["currency"], r["date"]): float(r["inr_per_unit"]) for r in fx}

    for c in range(n_cust):
        tries = 0
        while True:   # the two-word pool runs out above scale ~75: then add a third word
            tries += 1
            base = f"{rng.choice(WORDS_A)} {rng.choice(WORDS_B)}"
            if tries > 40:
                base = f"{rng.choice(WORDS_A)} {rng.choice(WORDS_A)} {rng.choice(WORDS_B)}"
            if base not in names_used:
                names_used.add(base)
                break
        kind = rng.choices(["inr", "fx", "gateway", "retainer"], [70, 10, 10, 10])[0]
        trade = f"{rng.choice(WORDS_A)}{rng.choice(['Kart', 'Mart', 'Loop', 'Hub', 'Direct'])}"
        notes = ""
        cur = "INR"
        if kind == "fx":
            cur = rng.choice(["USD", "EUR"])
            notes = f"Invoices raised in {cur}; customer remits by SWIFT."
        if kind == "gateway":
            notes = f"Customer trades as '{trade}' and settles through a payment gateway; gateway charges are borne by Kestrel."
        if kind == "retainer":
            notes = "Fortnightly retainer, fixed fee, net 15."
        customers.append({"customer_id": f"K{c:03d}", "legal_name": f"{base} {rng.choice(SUFFIX)}",
                          "known_aliases": base.upper() if rng.random() < 0.7 else "", "notes": notes,
                          "_base": base, "_kind": kind, "_trade": trade, "_cur": cur})

    def add_invoice(cust, due, amount=None):
        serial[0] += 1
        cur = cust["_cur"]
        if amount is None:
            amount = round(rng.choice([rng.randint(5, 400) * 1000 * 1.18, rng.uniform(5000, 450000)]), 2)
            if cur != "INR":
                amount = round(rng.uniform(500, 9000), 2)
        inv = {"invoice_id": f"V{serial[0]:05d}", "customer_id": cust["customer_id"],
               "invoice_no": f"KS/27-28/{serial[0]:04d}", "po_number": f"PO-{rng.randint(100000, 999999)}",
               "description": f"{rng.choice(SERVICES)} - {rng.choice(CITIES)} - {rng.choice(MONTHS)} 2027",
               "amount": f"{amount:.2f}", "currency": cur, "invoice_date": day(due - 30), "due_date": day(due)}
        invoices.append(inv)
        return inv

    def inr_value(inv, on):
        a = float(inv["amount"])
        if inv["currency"] == "INR":
            return a
        return a * fx_map[(inv["currency"], day(on))] * (1 - rng.uniform(0, 0.004))

    def short_name(cust):
        b = cust["_base"].upper()
        r = rng.random()
        if r < 0.4:
            return cust["legal_name"].upper()
        if r < 0.7:
            return b
        return b.replace(" ", "")[: rng.randint(8, max(8, len(b) - 1))]

    def desc_for(cust, invs, u):
        sn = short_name(cust)
        r = rng.random()
        if r < 0.3:
            return f"NEFT CR {sn} BILL " + " ".join(i["invoice_no"][-4:] for i in invs)
        if r < 0.55:
            return f"RTGS {sn} {u[-6:]}"
        if r < 0.75:
            return f"NEFT/{u}/{sn}/"
        if r < 0.85:
            return f"UPI/{u}"
        return f"NEFT INWARD {u}"

    def email(cust, d, body, attach=None):
        name = f"msg_{len(emails) + 1:05d}.txt"
        hdr = f"From: ap <ap@{cust['_base'].split()[0].lower()}.example>\nDate: {day(d)}\n"
        if attach:
            hdr += f"Attachment: {attach}\n"
        emails.append((name, hdr + "\n" + body + f"\n\nRegards,\nAccounts\n{cust['legal_name']}\n"))

    for cust in customers:
        n_inv = rng.randint(2, 7) * scale // 19 + rng.randint(1, 3) + 2
        dues = sorted(rng.randint(10, 220) for _ in range(n_inv))
        if cust["_kind"] == "retainer":
            amt = rng.choice([70800, 88500, 59000])
            dues = list(range(rng.randint(10, 24), 230, 14))
            invs = [add_invoice(cust, dd, amt) for dd in dues]
        else:
            invs = [add_invoice(cust, dd) for dd in dues]
        k = 0
        while k < len(invs):
            inv = invs[k]
            due = int((date.fromisoformat(inv["due_date"]) - start).days)
            pay = due + rng.randint(-3, 15)
            r = rng.random()
            if r < 0.15:   # unpaid
                k += 1
                continue
            u = utr()
            if cust["_kind"] == "gateway":
                pat, _ = rng.choice(GATEWAYS)
                amt = round(inr_value(inv, pay) * (1 - rng.uniform(0.01, 0.025)), 2)
                t = new_txn()
                bank.append({"txn_id": t, "date": day(pay), "description": pat.format(u=u, t=cust["_trade"].upper()),
                             "amount_inr": f"{amt:.2f}"})
                truth.append({"bank_ids": [t], "invoice_ids": [inv["invoice_id"]], "tags": ["gateway_fee"]})
                k += 1
                continue
            if r < 0.27 and cust["_kind"] == "inr" and k + 2 < len(invs):   # batch
                group = invs[k:k + rng.randint(2, 3)]
                pay = max(int((date.fromisoformat(g["due_date"]) - start).days) for g in group) + rng.randint(0, 5)
                amt = round(sum(inr_value(g, pay) for g in group) - rng.choice([0, 0, 15.5, 23.6]), 2)
                t = new_txn()
                bank.append({"txn_id": t, "date": day(pay), "description": desc_for(cust, group, u), "amount_inr": f"{amt:.2f}"})
                truth.append({"bank_ids": [t], "invoice_ids": [g["invoice_id"] for g in group], "tags": ["batch"]})
                if rng.random() < 0.5:
                    email(cust, pay, f"Paid INR {amt:,.2f} for " + ", ".join(g["invoice_no"] for g in group) + f", UTR {u}.")
                k += len(group)
                continue
            if r < 0.32 and cust["_kind"] == "inr":   # split with an email
                a = float(inv["amount"])
                p1 = round(a * rng.uniform(0.3, 0.7), 2)
                t1, t2 = new_txn(), new_txn()
                bank.append({"txn_id": t1, "date": day(pay), "description": f"NEFT CR {short_name(cust)}", "amount_inr": f"{p1:.2f}"})
                bank.append({"txn_id": t2, "date": day(pay + rng.randint(5, 25)), "description": f"NEFT INWARD {utr()}",
                             "amount_inr": f"{a - p1:.2f}"})
                email(cust, pay, f"Paid INR {p1:,.2f} against {inv['invoice_no']}, part 1 of 2, balance to follow.")
                truth.append({"bank_ids": [t1, t2], "invoice_ids": [inv["invoice_id"]], "tags": ["split"]})
                k += 1
                continue
            if r < 0.36:   # bounce then maybe retry
                t1, t2 = new_txn(), new_txn()
                amt = round(inr_value(inv, pay), 2)
                bank.append({"txn_id": t1, "date": day(pay), "description": f"NEFT/{u}/{short_name(cust)}/", "amount_inr": f"{amt:.2f}"})
                bank.append({"txn_id": t2, "date": day(pay + 3), "description": f"RETURN NEFT {u} ACCT CLOSED", "amount_inr": f"{-amt:.2f}"})
                if rng.random() < 0.5:
                    t3 = new_txn()
                    bank.append({"txn_id": t3, "date": day(pay + 6), "description": f"NEFT CR {short_name(cust)}", "amount_inr": f"{amt:.2f}"})
                    truth.append({"bank_ids": [t3], "invoice_ids": [inv["invoice_id"]], "tags": ["retry"]})
                k += 1
                continue
            amt = round(inr_value(inv, pay) - (rng.choice([0, 0, 0, 11.8, 23.6, 47.2]) if inv["currency"] == "INR" else 0), 2)
            t = new_txn()
            desc = desc_for(cust, [inv], u)
            anonymous = desc.startswith(("UPI", "NEFT INWARD"))
            if anonymous and rng.random() < 0.35:     # explained by a scan
                scan = f"scan_{len(scans) + 1:05d}.jpg"
                scans.append((scan, [f"PAYMENT ADVICE", cust["legal_name"], f"1. {inv['invoice_no']}",
                                     f"Total amount paid: INR {amt:,.2f}", f"UTR {u}"]))
                email(cust, pay, "Kindly refer to the attached advice.", attach=scan)
            elif anonymous or rng.random() < 0.3:
                ref = inv["invoice_no"]
                if rng.random() < 0.1:   # customers sometimes quote the wrong number
                    ref = ref[:-4] + f"{int(ref[-4:]) + 1:04d}"
                email(cust, pay, f"Payment for {ref} of INR {amt:,.2f} has been made. UTR {u}.")
            bank.append({"txn_id": t, "date": day(pay), "description": desc, "amount_inr": f"{amt:.2f}"})
            truth.append({"bank_ids": [t], "invoice_ids": [inv["invoice_id"]], "tags": ["single"]})
            k += 1

    # noise: non-customer credits, promises, chatter
    for _ in range(12 * scale):
        t = new_txn()
        bank.append({"txn_id": t, "date": day(rng.randint(0, 230)), "description": rng.choice(
            ["INT CREDIT SB A/C", "GST REFUND CBIC", "INSURANCE CLAIM SETTL", f"TRF FROM {rng.choice(WORDS_A).upper()} RAO",
             f"IMPS {rng.choice(['NEHA', 'AMIT', 'RAVI'])} {rng.randint(100000, 999999)} PERSONAL"]),
            "amount_inr": f"{rng.uniform(1000, 150000):.2f}"})
    for _ in range(len(emails) // 2 + 30 * scale):
        cust = rng.choice(customers)
        email(cust, rng.randint(0, 230), rng.choice([
            "Could you share an updated statement of account?", "Please send the delivery challan for our records.",
            "Payment of INR 1,00,000 has been approved and will be released in the coming days.",
            "Do you offer an early-payment discount on future invoices?"]))
    rng.shuffle(bank)

    os.makedirs(os.path.join(out, "remittances"), exist_ok=True)

    def w(name, rows, cols):
        with open(os.path.join(out, name), "w", newline="") as f:
            wr = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            wr.writeheader()
            wr.writerows(rows)
    w("customers.csv", customers, ["customer_id", "legal_name", "known_aliases", "notes"])
    w("invoices.csv", invoices, ["invoice_id", "customer_id", "invoice_no", "po_number", "description", "amount",
                                 "currency", "invoice_date", "due_date"])
    w("bank.csv", bank, ["txn_id", "date", "description", "amount_inr"])
    w("fx_rates.csv", fx, ["date", "currency", "inr_per_unit"])
    for name, text in emails:
        with open(os.path.join(out, "remittances", name), "w") as f:
            f.write(text)
    transcripts = {}
    for name, lines in scans:
        with open(os.path.join(out, "remittances", name), "wb") as f:
            f.write(b"\xff\xd8\xff\xe0synthetic:" + name.encode())   # real scans differ byte-wise
        transcripts[name] = "\n".join(lines)
    with open(os.path.join(out, "answers.json"), "w") as f:
        json.dump({"seed": seed, "groups": truth}, f)
    with open(os.path.join(out, "scan_transcripts.json"), "w") as f:
        json.dump(transcripts, f)
    return {"customers": len(customers), "invoices": len(invoices), "bank": len(bank), "emails": len(emails),
            "scans": len(scans), "truth_groups": len(truth)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--scale", type=int, default=19)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    print(generate(a.out, a.scale, a.seed))
