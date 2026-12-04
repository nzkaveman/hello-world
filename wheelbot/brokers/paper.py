"""In-memory simulated broker.

Prices options with Black-Scholes from a per-symbol implied volatility, fills
limit orders that sit inside the bid/ask, and settles expirations
(assignment / call-away) when the clock is advanced.
"""

from __future__ import annotations

import itertools
from datetime import date, datetime, time, timedelta

from ..models import Account, Fill, OptionPosition, OptionQuote, OptionType, StockPosition
from ..occ import format_occ, parse_occ
from ..pricing import bs_delta, bs_price
from .base import Broker


class PaperBroker(Broker):
    def __init__(
        self,
        cash: float,
        prices: dict[str, float],
        vols: dict[str, float] | None = None,
        start: date | None = None,
        rate: float = 0.04,
        spread_pct: float = 0.05,
    ):
        self.cash = cash
        self.prices = dict(prices)
        self.vols = {s: 0.25 for s in prices} | (vols or {})
        self.date = start or date.today()
        self.rate = rate
        self.spread_pct = spread_pct
        self.stocks: dict[str, list] = {}  # sym -> [qty, avg_price]
        self.options: dict[str, list] = {}  # occ -> [qty, avg_price]
        self.fills: list[tuple[datetime, Fill]] = []
        self.events: list[str] = []  # assignments, expirations; for reporting
        self._ids = itertools.count(1)

    # -------------------------------------------------------------- simulation

    def advance(self, new_date: date, prices: dict[str, float] | None = None) -> None:
        """Move the clock forward, update prices, then settle expired options."""
        self.date = new_date
        if prices:
            self.prices.update(prices)
        for occ in [o for o in self.options]:
            under, exp, type_, strike = parse_occ(occ)
            if exp > new_date:
                continue
            qty, _ = self.options.pop(occ)
            spot = self.prices[under]
            itm = spot < strike if type_ is OptionType.PUT else spot > strike
            if not itm:
                self.events.append(f"{new_date} {occ} expired worthless")
                continue
            # Exercised: long buys/sells shares at strike; short is assigned.
            shares = qty * 100 * (1 if type_ is OptionType.CALL else -1)  # +buy / -sell
            self._trade_stock(under, shares, strike)
            verb = "assigned" if qty < 0 else "exercised"
            self.events.append(f"{new_date} {occ} {verb}: {shares:+d} {under} @ {strike:g}")

    def _trade_stock(self, sym: str, shares: int, price: float) -> None:
        qty, avg = self.stocks.get(sym, [0, 0.0])
        self.cash -= shares * price
        new_qty = qty + shares
        if new_qty == 0:
            self.stocks.pop(sym, None)
            return
        if qty == 0 or (qty > 0) == (shares > 0):
            avg = (qty * avg + shares * price) / new_qty
        self.stocks[sym] = [new_qty, avg]

    # ------------------------------------------------------------------ broker

    def today(self) -> date:
        return self.date

    def now(self) -> datetime:
        return datetime.combine(self.date, time(23, 59))

    def is_market_open(self) -> bool:
        return True

    def get_account(self) -> Account:
        collateral = sum(
            parse_occ(occ)[3] * 100 * -qty
            for occ, (qty, _) in self.options.items()
            if qty < 0 and parse_occ(occ)[2] is OptionType.PUT
        )
        return Account(cash=self.cash, buying_power=self.cash - collateral, equity=self.equity())

    def equity(self) -> float:
        stock = sum(q * self.prices[s] for s, (q, _) in self.stocks.items())
        opts = sum(qty * 100 * self._quote(occ).mid for occ, (qty, _) in self.options.items())
        return self.cash + stock + opts

    def get_positions(self):
        stocks = {s: StockPosition(s, q, a) for s, (q, a) in self.stocks.items()}
        opts = []
        for occ, (qty, avg) in self.options.items():
            under, exp, type_, strike = parse_occ(occ)
            opts.append(OptionPosition(occ, under, type_, strike, exp, qty, avg))
        return stocks, opts

    def get_stock_prices(self, symbols):
        return {s: self.prices[s] for s in symbols if s in self.prices}

    def get_option_chain(self, underlying, type_, exp_from, exp_to):
        spot = self.prices[underlying]
        step = 1.0 if spot < 200 else 5.0
        lo, hi = int(spot * 0.7 / step), int(spot * 1.3 / step) + 1
        out = []
        d = exp_from
        while d <= exp_to:
            if d.weekday() == 4:  # Friday expirations
                for k in range(lo, hi + 1):
                    out.append(self._quote(format_occ(underlying, d, type_, k * step)))
            d += timedelta(days=1)
        return out

    def get_option_quotes(self, symbols):
        return {s: self._quote(s) for s in symbols}

    def _quote(self, occ: str) -> OptionQuote:
        under, exp, type_, strike = parse_occ(occ)
        spot, vol = self.prices[under], self.vols[under]
        t = max((exp - self.date).days, 0) / 365
        mid = bs_price(type_, spot, strike, t, vol, self.rate)
        half = max(0.01, mid * self.spread_pct / 2)
        return OptionQuote(
            symbol=occ, underlying=under, type=type_, strike=strike, expiration=exp,
            bid=round(max(mid - half, 0.0), 2), ask=round(mid + half, 2),
            delta=bs_delta(type_, spot, strike, t, vol, self.rate), implied_vol=vol,
            open_interest=1000,
        )

    def pending_underlyings(self) -> set[str]:
        return set()  # paper orders fill or reject immediately

    def submit_option_order(self, option_symbol, side, qty, limit_price, intent):
        q = self._quote(option_symbol)
        marketable = limit_price >= q.bid if side == "sell" else limit_price <= q.ask
        if not marketable or not (q.bid - 1e-9 <= limit_price <= q.ask + 1e-9):
            raise RuntimeError(f"paper order rejected: {side} {option_symbol} @ {limit_price} vs {q.bid}/{q.ask}")
        signed = -qty if side == "sell" else qty
        held, avg = self.options.get(option_symbol, [0, 0.0])
        new = held + signed
        if new == 0:
            self.options.pop(option_symbol)
        else:
            if held == 0 or (held > 0) == (signed > 0):
                avg = (abs(held) * avg + qty * limit_price) / abs(new)
            self.options[option_symbol] = [new, avg]
        self.cash += -signed * limit_price * 100
        oid = f"paper-{next(self._ids)}"
        fill = Fill(oid, option_symbol, q.underlying, side, qty, limit_price)
        self.fills.append((self.now(), fill))
        return oid

    def get_option_fills(self, since):
        return [f for t, f in self.fills if since is None or t >= since]
