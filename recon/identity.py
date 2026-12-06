"""Customer identity index: which customer(s) can a piece of text refer to?

Keys come from legal names (with and without legal suffixes), known aliases, trading names
from contract notes and names learned from email signatures. Bank descriptions are matched
token by token: a run of name tokens must either equal a key at a token boundary, or be a
truncation of a key when the run is cut off. When more than one customer fits the best
match, the result is ambiguous and must not be used as proof of identity.
"""

import re

from collections import defaultdict

from .model import Customer
from .text import alnum, strip_legal_suffix

MIN_KEY_LEN = 5
MIN_TRUNCATED_LEN = 6

# ID-15: romanised Indian names are spelt many ways (SHRI / SRI / SHREE, LAKSHMI / LAXMI / LAKSMI).
_FOLD_RULES = [("KSH", "X"), ("KS", "X"), ("SHR", "SR"), ("EE", "I"), ("II", "I"), ("OO", "U"), ("W", "V"),
               ("PH", "F"), ("TH", "T"), ("DH", "D"), ("BH", "B"), ("GH", "G"), ("KH", "K"), ("CH", "C"),
               ("SH", "S"), ("AA", "A"), ("Z", "J"), ("Q", "K")]


def fold(token: str) -> str:
    """Spelling-insensitive form of one name token (applied only when the exact form matches nothing)."""
    t = re.sub(r"[^A-Z]", "", token.upper())
    for a, b in _FOLD_RULES:
        t = t.replace(a, b)
    t = re.sub(r"(.)\1+", r"\1", t)                       # doubled letters
    if len(t) > 3 and t.endswith("A"):
        t = t[:-1]                                         # RAMA / RAM, KRISHNA / KRISHN
    return t


class IdentityIndex:
    def __init__(self, customers: dict[str, Customer]):
        self.keys: dict[str, set] = defaultdict(set)     # alnum key -> customer ids
        self.fold_keys: dict[str, set] = defaultdict(set)   # folded key -> customer ids (ID-15)
        self.customers = customers
        # ID-14: two master-data records with the same legal name (suffix-insensitive) are one legal entity
        by_name = defaultdict(set)
        for c in customers.values():
            by_name[alnum(strip_legal_suffix(c.legal_name))].add(c.customer_id)
        self.entity = {}
        for cids in by_name.values():
            for cid in cids:
                self.entity[cid] = min(cids)
        self.same_entity = {cid: {x for x in self.entity if self.entity[x] == e} for cid, e in self.entity.items()}
        for c in customers.values():
            for name in [c.legal_name, *c.aliases, *c.trading_names]:
                self.add(name, c.customer_id)

    def add(self, name: str, customer_id: str):
        group = self.same_entity.get(customer_id, {customer_id}) if hasattr(self, "same_entity") else {customer_id}
        for variant in (name, strip_legal_suffix(name)):
            k = alnum(variant)
            if len(k) >= MIN_KEY_LEN:
                self.keys[k] |= group
            fk = "".join(fold(t) for t in re.findall(r"[A-Za-z]+", variant))
            if len(fk) >= MIN_KEY_LEN + 2:
                self.fold_keys[fk] |= group

    def _ambiguous(self, cids) -> bool:
        return len({self.entity.get(c, c) for c in cids}) > 1

    def match_run(self, tokens: list[str]) -> tuple[dict, bool, int]:
        """Match one run of name tokens. Returns ({customer_id: 'full'|'truncated'}, ambiguous, matched_len)."""
        best: dict = {}
        best_len = 0
        prefix = ""
        for k, tok in enumerate(tokens):
            prefix += alnum(tok)
            last = k == len(tokens) - 1
            hits = {}
            for cid in self.keys.get(prefix, ()):
                hits[cid] = "full"
            if last and len(prefix) >= MIN_TRUNCATED_LEN:
                for key, cids in self.keys.items():
                    if len(key) > len(prefix) and key.startswith(prefix):
                        for cid in cids:
                            hits.setdefault(cid, "truncated")
            if hits and len(prefix) >= best_len:
                best, best_len = hits, len(prefix)
        if not best:
            # spelling variants of the whole run, full-token only (never a truncation of a folded key)
            fp = ""
            for tok in tokens:
                fp += fold(tok)
                cids = self.fold_keys.get(fp)
                if cids and len(fp) >= MIN_KEY_LEN + 2:
                    best, best_len = {cid: "truncated" for cid in cids}, len(fp)
        return best, self._ambiguous(best), best_len

    def match_bank_runs(self, runs: list[list[str]]) -> tuple[dict, bool]:
        """Best identity across all name runs of a bank description."""
        best, best_len, amb = {}, 0, False
        for run in runs:
            for start in range(len(run)):
                hits, ambiguous, n = self.match_run(run[start:])
                if hits and n > best_len:
                    best, best_len, amb = hits, n, ambiguous
        return best, amb

    def match_with_rail_words(self, tokens: list[str]) -> tuple[dict, bool]:
        """ID-11: a customer whose name starts with a rail word ('NEFT Enterprises'). Only exact, whole keys of
        at least two tokens count, so 'NEFT CR 99887766' never names anyone."""
        best, best_len = {}, 0
        for i in range(len(tokens)):
            prefix = ""
            for j in range(i, len(tokens)):
                if not tokens[j].isalpha():
                    break
                prefix += tokens[j]
                cids = self.keys.get(prefix)
                if cids and j > i and len(prefix) > best_len:
                    best, best_len = {c: "full" for c in cids}, len(prefix)
        return best, self._ambiguous(best)

    def customers_in_text(self, text: str) -> dict[str, int]:
        """Customers whose full name (or alias) appears in free text, with the position of the last mention."""
        words = re.findall(r"[A-Za-z0-9]+", text.upper())
        norm, starts, ends = "", set(), set()
        for wd in words:
            starts.add(len(norm))
            norm += wd
            ends.add(len(norm))
        hits = []                                     # (start, end, cid): only whole-word mentions count
        for key, cids in self.keys.items():
            if len(key) < 8 and len(cids) > 1:
                continue
            pos = norm.find(key)
            while pos >= 0:
                if pos in starts and pos + len(key) in ends:
                    hits += [(pos, pos + len(key), cid) for cid in cids]
                pos = norm.find(key, pos + 1)
        # a mention inside a longer mention of another customer ("ORION" inside "BLUE ORION FOODS") is not a mention
        found = {}
        for s, e, cid in hits:
            if any(s2 <= s and e <= e2 and (e2 - s2) > (e - s) and cid2 != cid for s2, e2, cid2 in hits):
                continue
            found[cid] = max(found.get(cid, -1), s)
        return found
