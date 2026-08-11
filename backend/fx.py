"""Currency normalization.

Every cap in Aegis is denominated in USD. Before this module existed, a cap
comparison used the raw `amount` whatever currency it carried, so 5,000 KWD
(about $16,300) sailed past a $5,000 per-transaction ceiling. Normalization
happens once, at the front of the pipeline, and the normalized figure is what
every downstream control and the audit record use.

Rates live in the `fx_rates` table so an operator can correct one without a
deploy. There is deliberately no live rate feed: an unavailable rate must never
turn into a permissive default, so a missing rate is a DENY, not a guess. The
production step is a rate source with staleness bounds behind `RateSource`.
"""
from __future__ import annotations

from typing import Optional

# USD per one unit of the currency. Static demo table; the store overrides it.
DEFAULT_RATES: dict[str, float] = {
    "USD": 1.0,
    "EUR": 1.09,
    "GBP": 1.27,
    "JPY": 0.0067,
    "CHF": 1.12,
    "CAD": 0.74,
    "AUD": 0.66,
    "SGD": 0.75,
    "INR": 0.012,
    "KWD": 3.26,
    "BHD": 2.65,
    "OMR": 2.60,
    "AED": 0.27,
    "SAR": 0.27,
    "MXN": 0.058,
    "BRL": 0.18,
}


class MissingRate(Exception):
    """Raised when no rate is known for a currency. Callers must fail closed."""

    def __init__(self, currency: str):
        super().__init__(f"no FX rate for currency '{currency}'")
        self.currency = currency


class FXTable:
    def __init__(self, rates: Optional[dict[str, float]] = None):
        self._rates: dict[str, float] = dict(rates or DEFAULT_RATES)

    def set_rate(self, currency: str, usd_per_unit: float) -> None:
        if usd_per_unit <= 0:
            raise ValueError("rate must be positive")
        self._rates[currency.upper()] = float(usd_per_unit)

    def rate(self, currency: str) -> float:
        r = self._rates.get((currency or "USD").upper())
        if r is None:
            raise MissingRate(currency)
        return r

    def to_usd(self, amount: float, currency: str) -> float:
        return round(amount * self.rate(currency), 2)

    def as_dict(self) -> dict[str, float]:
        return dict(self._rates)
