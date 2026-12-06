"""Decision policy: match, review or leave unmatched, by expected value under the live price sheet."""

from dataclasses import dataclass

DEFAULT_PRICES = {"correct_match": 500, "wrong_match": -2000, "review": -100,
                  "review_was_right_bonus": 300, "llm_inr_multiplier": 100}


@dataclass(frozen=True)
class DecisionPolicy:
    correct: float
    wrong: float          # positive magnitude
    review: float         # positive magnitude
    review_bonus: float
    llm_multiplier: float

    @classmethod
    def from_prices(cls, prices: dict | None) -> "DecisionPolicy":
        p = dict(DEFAULT_PRICES)
        for k, v in (prices or {}).items():
            try:
                p[k] = float(v)
            except (TypeError, ValueError):
                pass
        return cls(correct=p["correct_match"], wrong=abs(p["wrong_match"]), review=abs(p["review"]),
                   review_bonus=p["review_was_right_bonus"], llm_multiplier=p["llm_inr_multiplier"])

    def ev_match(self, p: float) -> float:
        return p * self.correct - (1 - p) * self.wrong

    def ev_review(self, p: float) -> float:
        return p * self.review_bonus - self.review

    def action(self, p: float) -> str:
        m, r = self.ev_match(p), self.ev_review(p)
        if m >= r and m > 0:
            return "match"
        if r > 0:
            return "review"
        return "skip"

    @property
    def match_threshold(self) -> float:
        """Smallest p at which matching beats both reviewing and skipping."""
        lo, hi = 0.0, 1.0
        for _ in range(50):
            mid = (lo + hi) / 2
            if self.action(mid) == "match":
                hi = mid
            else:
                lo = mid
        return hi

    def llm_call_value_inr(self, usd: float) -> float:
        return usd * 85.0 * self.llm_multiplier
