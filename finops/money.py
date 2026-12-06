"""Exact money: integer minor units per currency, Decimal at the edges, never float arithmetic.

Currency precision is data (ISO 4217 exponent), not code: JPY has 0 decimals, KWD 3.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

# ISO 4217 minor-unit exponents. Add a currency by adding a row (or Currency.register at runtime).
_EXPONENTS = {"INR": 2, "USD": 2, "EUR": 2, "GBP": 2, "SGD": 2, "AED": 2, "JPY": 0, "KWD": 3, "BHD": 3}


class CurrencyError(ValueError):
    pass


class Currency:
    @staticmethod
    def exponent(code: str) -> int:
        try:
            return _EXPONENTS[code]
        except KeyError:
            raise CurrencyError(f"unsupported currency {code!r}") from None

    @staticmethod
    def register(code: str, exponent: int):
        if not (len(code) == 3 and code.isalpha() and code.isupper()) or exponent not in (0, 1, 2, 3, 4):
            raise CurrencyError(f"bad currency definition {code}/{exponent}")
        _EXPONENTS[code] = exponent

    @staticmethod
    def supported() -> list[str]:
        return sorted(_EXPONENTS)


@dataclass(frozen=True, order=True)
class Money:
    minor: int
    currency: str

    def __post_init__(self):
        if not isinstance(self.minor, int) or isinstance(self.minor, bool):
            raise TypeError("Money.minor must be int")
        Currency.exponent(self.currency)

    # ---- construction ----
    @classmethod
    def parse(cls, text, currency: str, rounding=ROUND_HALF_EVEN) -> "Money":
        """'1,23,456.785' -> Money. Rounds half-even to the currency's precision; rejects NaN/inf/garbage."""
        if isinstance(text, float):
            text = repr(text)          # shortest repr, so 0.1 stays "0.1"
        s = str(text).strip().replace(",", "").replace("_", "")
        try:
            d = Decimal(s)
        except InvalidOperation:
            raise ValueError(f"not an amount: {text!r}") from None
        if not d.is_finite():
            raise ValueError(f"not a finite amount: {text!r}")
        exp = Currency.exponent(currency)
        q = d.scaleb(exp).quantize(Decimal(1), rounding=rounding)
        return cls(int(q), currency)

    @classmethod
    def zero(cls, currency: str) -> "Money":
        return cls(0, currency)

    def to_decimal(self) -> Decimal:
        return Decimal(self.minor).scaleb(-Currency.exponent(self.currency))

    def __str__(self):
        return f"{self.currency} {self.to_decimal():,.{Currency.exponent(self.currency)}f}"

    # ---- arithmetic (same currency only) ----
    def _same(self, other: "Money"):
        if not isinstance(other, Money):
            raise TypeError("Money arithmetic needs Money")
        if other.currency != self.currency:
            raise CurrencyError(f"currency mismatch {self.currency} vs {other.currency}")

    def __add__(self, other):
        self._same(other)
        return Money(self.minor + other.minor, self.currency)

    def __sub__(self, other):
        self._same(other)
        return Money(self.minor - other.minor, self.currency)

    def __neg__(self):
        return Money(-self.minor, self.currency)

    def is_zero(self):
        return self.minor == 0

    def allocate(self, weights: list[int]) -> list["Money"]:
        """Split into parts proportional to integer weights; largest remainder, so parts always sum exactly."""
        if not weights or any(w < 0 for w in weights) or sum(weights) == 0:
            raise ValueError("weights must be non-negative and not all zero")
        total = sum(weights)
        sign = -1 if self.minor < 0 else 1
        amt = abs(self.minor)
        base = [amt * w // total for w in weights]
        rema = sorted(range(len(weights)), key=lambda i: (-(amt * weights[i] % total), i))
        for i in rema[: amt - sum(base)]:
            base[i] += 1
        return [Money(sign * b, self.currency) for b in base]

    def convert(self, rate: Decimal | str, to: str, rounding=ROUND_HALF_EVEN) -> "Money":
        """Convert at `rate` units of `to` per one unit of self.currency. Rate must be explicit and positive."""
        r = Decimal(str(rate))
        if not r.is_finite() or r <= 0:
            raise ValueError(f"bad FX rate {rate!r}")
        return Money.parse(self.to_decimal() * r, to, rounding)


def total(items, currency: str) -> Money:
    out = Money.zero(currency)
    for m in items:
        out = out + m
    return out
