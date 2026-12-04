"""OCC option symbol helpers (e.g. ``AAPL250117P00150000``)."""

from __future__ import annotations

import re
from datetime import date

from .models import OptionType

_OCC = re.compile(r"^([A-Z.]{1,6})(\d{6})([CP])(\d{8})$")


def format_occ(underlying: str, expiration: date, type_: OptionType, strike: float) -> str:
    cp = "C" if type_ is OptionType.CALL else "P"
    return f"{underlying}{expiration:%y%m%d}{cp}{round(strike * 1000):08d}"


def parse_occ(symbol: str) -> tuple[str, date, OptionType, float]:
    m = _OCC.match(symbol.replace(" ", ""))
    if not m:
        raise ValueError(f"not an OCC option symbol: {symbol!r}")
    root, ymd, cp, strike = m.groups()
    exp = date(2000 + int(ymd[:2]), int(ymd[2:4]), int(ymd[4:6]))
    type_ = OptionType.CALL if cp == "C" else OptionType.PUT
    return root, exp, type_, int(strike) / 1000


def is_occ(symbol: str) -> bool:
    return bool(_OCC.match(symbol.replace(" ", "")))
