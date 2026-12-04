"""Persistent premium ledger.

Brokers forget the premium once an option expires, so we record it here. The
"cycle" premium is net premium collected since the symbol last had no shares
called away; the strategy uses it to lower the covered-call strike floor.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .models import Fill


class Ledger:
    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None
        self.data = {"last_fill_check": None, "seen_orders": [], "symbols": {}}
        if self.path and self.path.exists():
            self.data.update(json.loads(self.path.read_text()))

    def _sym(self, symbol: str) -> dict:
        return self.data["symbols"].setdefault(
            symbol, {"total_premium": 0.0, "cycle_premium": 0.0, "last_shares": 0, "cycles_completed": 0}
        )

    @property
    def last_fill_check(self) -> datetime | None:
        v = self.data["last_fill_check"]
        return datetime.fromisoformat(v) if v else None

    def record_fills(self, fills: list[Fill], checked_at: datetime) -> int:
        seen = set(self.data["seen_orders"])
        n = 0
        for f in fills:
            if f.order_id in seen:
                continue
            sign = 1 if f.side == "sell" else -1
            amount = sign * f.price * f.qty * 100
            s = self._sym(f.underlying)
            s["total_premium"] += amount
            s["cycle_premium"] += amount
            seen.add(f.order_id)
            n += 1
        # Keep the dedupe list bounded.
        self.data["seen_orders"] = sorted(seen)[-1000:]
        self.data["last_fill_check"] = checked_at.isoformat()
        return n

    def observe_shares(self, symbol: str, shares: int) -> None:
        """Close out the cycle when shares that were held are gone (called away)."""
        s = self._sym(symbol)
        if s["last_shares"] > 0 and shares == 0:
            s["cycle_premium"] = 0.0
            s["cycles_completed"] += 1
        s["last_shares"] = shares

    def cycle_premium(self, symbol: str) -> float:
        return self._sym(symbol)["cycle_premium"]

    def save(self) -> None:
        if self.path:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2))
            tmp.replace(self.path)
