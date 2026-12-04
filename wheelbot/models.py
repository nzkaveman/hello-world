"""Plain data types shared by the strategy, brokers and bot."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum


class OptionType(str, Enum):
    PUT = "put"
    CALL = "call"


class ActionKind(str, Enum):
    SELL_PUT = "sell_to_open_put"
    SELL_CALL = "sell_to_open_call"
    BUY_TO_CLOSE = "buy_to_close"


@dataclass(frozen=True)
class OptionQuote:
    """One option contract with its current market."""

    symbol: str  # OCC symbol, e.g. AAPL250117P00150000
    underlying: str
    type: OptionType
    strike: float
    expiration: date
    bid: float
    ask: float
    delta: float | None = None  # puts negative, calls positive
    implied_vol: float | None = None
    open_interest: int | None = None

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_pct(self) -> float:
        """Bid/ask spread as a fraction of the mid price."""
        mid = self.mid
        return (self.ask - self.bid) / mid if mid > 0 else float("inf")

    def dte(self, today: date) -> int:
        return (self.expiration - today).days


@dataclass(frozen=True)
class StockPosition:
    symbol: str
    qty: int
    avg_price: float


@dataclass(frozen=True)
class OptionPosition:
    symbol: str  # OCC symbol
    underlying: str
    type: OptionType
    strike: float
    expiration: date
    qty: int  # negative = short
    avg_price: float  # per-share premium at entry (always positive)


@dataclass(frozen=True)
class Account:
    cash: float
    buying_power: float  # cash still free to secure new puts
    equity: float


@dataclass
class Action:
    kind: ActionKind
    underlying: str
    option_symbol: str
    qty: int
    limit_price: float
    reason: str = ""


@dataclass(frozen=True)
class Fill:
    """A filled option order, used to track premium collected."""

    order_id: str
    option_symbol: str
    underlying: str
    side: str  # "sell" or "buy"
    qty: int
    price: float  # per share


@dataclass
class Snapshot:
    """Everything the strategy needs to decide, gathered once per cycle."""

    today: date
    account: Account
    stocks: dict[str, StockPosition] = field(default_factory=dict)
    options: list[OptionPosition] = field(default_factory=list)
    prices: dict[str, float] = field(default_factory=dict)
    # Underlyings that already have an open (unfilled) order; skip them.
    pending: set[str] = field(default_factory=set)
