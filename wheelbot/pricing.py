"""Black-Scholes pricing, used by the paper broker and as a delta fallback."""

from __future__ import annotations

import math

from .models import OptionType


def _norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _d1_d2(spot: float, strike: float, t: float, vol: float, rate: float) -> tuple[float, float]:
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * t) / (vol * math.sqrt(t))
    return d1, d1 - vol * math.sqrt(t)


def bs_price(type_: OptionType, spot: float, strike: float, t: float, vol: float, rate: float = 0.04) -> float:
    """Price per share. ``t`` is in years."""
    if t <= 0 or vol <= 0:
        intrinsic = spot - strike if type_ is OptionType.CALL else strike - spot
        return max(intrinsic, 0.0)
    d1, d2 = _d1_d2(spot, strike, t, vol, rate)
    disc = math.exp(-rate * t)
    if type_ is OptionType.CALL:
        return spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
    return strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def bs_delta(type_: OptionType, spot: float, strike: float, t: float, vol: float, rate: float = 0.04) -> float:
    if t <= 0 or vol <= 0:
        itm = spot > strike if type_ is OptionType.CALL else spot < strike
        return (1.0 if type_ is OptionType.CALL else -1.0) if itm else 0.0
    d1, _ = _d1_d2(spot, strike, t, vol, rate)
    return _norm_cdf(d1) if type_ is OptionType.CALL else _norm_cdf(d1) - 1


def round_to_tick(price: float, up: bool) -> float:
    """Round to a valid option tick: $0.01 under $3, $0.05 at or above."""
    tick = 0.01 if price < 3 else 0.05
    steps = price / tick
    steps = math.ceil(steps - 1e-9) if up else math.floor(steps + 1e-9)
    return round(max(steps * tick, 0.01), 2)
