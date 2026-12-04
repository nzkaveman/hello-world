"""Broker interface the bot depends on."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime

from ..models import Account, Fill, OptionPosition, OptionQuote, OptionType, StockPosition


class Broker(ABC):
    @abstractmethod
    def today(self) -> date: ...

    @abstractmethod
    def now(self) -> datetime:
        """Current time on the broker's clock (timezone-aware or naive, consistently)."""

    @abstractmethod
    def is_market_open(self) -> bool: ...

    @abstractmethod
    def get_account(self) -> Account: ...

    @abstractmethod
    def get_positions(self) -> tuple[dict[str, StockPosition], list[OptionPosition]]: ...

    @abstractmethod
    def get_stock_prices(self, symbols: list[str]) -> dict[str, float]: ...

    @abstractmethod
    def get_option_chain(
        self, underlying: str, type_: OptionType, exp_from: date, exp_to: date
    ) -> list[OptionQuote]: ...

    @abstractmethod
    def get_option_quotes(self, symbols: list[str]) -> dict[str, OptionQuote]: ...

    @abstractmethod
    def pending_underlyings(self) -> set[str]:
        """Underlyings with open, unfilled orders."""

    @abstractmethod
    def submit_option_order(
        self, option_symbol: str, side: str, qty: int, limit_price: float, intent: str
    ) -> str:
        """Send a limit order. ``side`` is buy/sell, ``intent`` e.g. sell_to_open. Returns an order id."""

    @abstractmethod
    def get_option_fills(self, since: datetime | None) -> list[Fill]: ...
