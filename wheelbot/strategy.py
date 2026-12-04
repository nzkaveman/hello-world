"""The wheel: sell cash-secured puts, take assignment, sell covered calls, repeat.

``WheelStrategy.decide`` is pure decision logic. It reads a ``Snapshot`` and
market data, and returns the ``Action`` list to execute. It never sends orders.
"""

from __future__ import annotations

import logging
import math
from datetime import date, timedelta
from typing import Callable, Protocol

from .config import StrategyConfig
from .models import Action, ActionKind, OptionPosition, OptionQuote, OptionType, Snapshot
from .occ import parse_occ
from .pricing import bs_delta, round_to_tick

log = logging.getLogger(__name__)


class MarketData(Protocol):
    def get_option_chain(
        self, underlying: str, type_: OptionType, exp_from: date, exp_to: date
    ) -> list[OptionQuote]: ...

    def get_option_quotes(self, symbols: list[str]) -> dict[str, OptionQuote]: ...


class WheelStrategy:
    def __init__(self, cfg: StrategyConfig):
        self.cfg = cfg

    # ------------------------------------------------------------------ public

    def decide(
        self,
        snap: Snapshot,
        market: MarketData,
        cycle_premium: Callable[[str], float] = lambda _sym: 0.0,
    ) -> list[Action]:
        """Return the actions to take this cycle.

        ``cycle_premium(symbol)`` gives net premium (dollars) collected on the
        symbol during the current wheel cycle; it lowers the covered-call floor.
        """
        actions: list[Action] = []
        buying_power = snap.account.buying_power - self.cfg.cash_reserve

        for sym in self.cfg.symbols:
            if sym in snap.pending:
                log.info("%s: open order pending, skipping", sym)
                continue
            spot = snap.prices.get(sym)
            if not spot:
                log.warning("%s: no price, skipping", sym)
                continue

            shorts = [o for o in snap.options if o.underlying == sym and o.qty < 0]
            closes = self._manage_shorts(shorts, snap.today, market)
            if closes:
                # Re-open on a later cycle, once the close has filled.
                actions.extend(closes)
                continue

            stock = snap.stocks.get(sym)
            shares = stock.qty if stock else 0
            short_calls = sum(-o.qty for o in shorts if o.type is OptionType.CALL)
            short_puts = sum(-o.qty for o in shorts if o.type is OptionType.PUT)
            lots = shares // 100

            # Stage 2: we own shares -> sell covered calls against every lot.
            if lots > short_calls:
                floor = self._call_floor(stock.avg_price, shares, cycle_premium(sym))
                act = self._sell_call(sym, spot, lots - short_calls, floor, snap.today, market)
                if act:
                    actions.append(act)

            # Stage 1: no shares -> sell cash-secured puts.
            if lots == 0 and short_puts < self.cfg.max_contracts_per_symbol:
                committed = shares * spot + sum(
                    o.strike * 100 * -o.qty for o in shorts if o.type is OptionType.PUT
                )
                room = snap.account.equity * self.cfg.max_allocation_per_symbol - committed
                budget = min(room, buying_power)
                max_qty = self.cfg.max_contracts_per_symbol - short_puts
                act = self._sell_put(sym, spot, budget, max_qty, snap.today, market)
                if act:
                    actions.append(act)
                    buying_power -= act.qty * parse_occ(act.option_symbol)[3] * 100

        return actions

    # --------------------------------------------------------------- managing

    def _manage_shorts(
        self, shorts: list[OptionPosition], today: date, market: MarketData
    ) -> list[Action]:
        if not shorts:
            return []
        quotes = market.get_option_quotes([o.symbol for o in shorts])
        out = []
        for o in shorts:
            q = quotes.get(o.symbol)
            if q is None or q.ask <= 0:
                continue
            dte = (o.expiration - today).days
            target = o.avg_price * (1 - self.cfg.take_profit_pct)
            reason = None
            if q.ask <= target:
                captured = 1 - q.ask / o.avg_price if o.avg_price else 0
                reason = f"take profit: {captured:.0%} of ${o.avg_price:.2f} captured"
            elif self.cfg.close_at_dte and dte <= self.cfg.close_at_dte:
                reason = f"{dte} DTE <= close_at_dte {self.cfg.close_at_dte}"
            if reason:
                # Pay up to the mid (rounded up a tick), never more than the ask.
                limit = min(round_to_tick(q.mid, up=True), q.ask)
                out.append(
                    Action(ActionKind.BUY_TO_CLOSE, o.underlying, o.symbol, -o.qty, limit, reason)
                )
        return out

    # ---------------------------------------------------------------- opening

    def _call_floor(self, avg_price: float, shares: int, premium: float) -> float:
        mode = self.cfg.call_strike_floor
        if mode == "none":
            return 0.0
        if mode == "adjusted" and shares > 0:
            return avg_price - premium / shares
        return avg_price

    def _sell_call(
        self, sym: str, spot: float, qty: int, floor: float, today: date, market: MarketData
    ) -> Action | None:
        chain = self._chain(sym, OptionType.CALL, today, market)
        cands = [q for q in chain if q.strike >= floor and self._tradeable(q, spot, today)]
        best = self._closest_delta(cands, self.cfg.call_delta, spot, today)
        if best is None:
            log.info("%s: no covered call meets filters (floor %.2f)", sym, floor)
            return None
        return Action(
            ActionKind.SELL_CALL, sym, best.symbol, qty, _sell_limit(best),
            f"covered call {best.strike:g} exp {best.expiration} bid {best.bid:.2f}",
        )

    def _sell_put(
        self, sym: str, spot: float, budget: float, max_qty: int, today: date, market: MarketData
    ) -> Action | None:
        if budget <= 0 or max_qty <= 0:
            log.info("%s: no buying power / allocation room for a put", sym)
            return None
        chain = self._chain(sym, OptionType.PUT, today, market)
        cands = [
            q for q in chain
            if q.strike * 100 <= budget and q.strike <= spot
            and self._tradeable(q, spot, today)
        ]
        best = self._closest_delta(cands, self.cfg.put_delta, spot, today)
        if best is None:
            log.info("%s: no put meets filters within budget $%.0f", sym, budget)
            return None
        qty = min(max_qty, math.floor(budget / (best.strike * 100)))
        return Action(
            ActionKind.SELL_PUT, sym, best.symbol, qty, _sell_limit(best),
            f"cash-secured put {best.strike:g} exp {best.expiration} bid {best.bid:.2f}",
        )

    # ---------------------------------------------------------------- helpers

    def _chain(self, sym: str, type_: OptionType, today: date, market: MarketData) -> list[OptionQuote]:
        return market.get_option_chain(
            sym, type_, today + timedelta(days=self.cfg.min_dte), today + timedelta(days=self.cfg.max_dte)
        )

    def _tradeable(self, q: OptionQuote, spot: float, today: date) -> bool:
        c = self.cfg
        dte = q.dte(today)
        if not (c.min_dte <= dte <= c.max_dte):
            return False
        if q.bid < c.min_premium or q.spread_pct > c.max_spread_pct:
            return False
        if c.min_open_interest and q.open_interest is not None and q.open_interest < c.min_open_interest:
            return False
        collateral = q.strike if q.type is OptionType.PUT else spot
        annual = (q.bid / collateral) * 365 / max(dte, 1)
        return annual >= c.min_annual_yield

    def _closest_delta(
        self, cands: list[OptionQuote], target: float, spot: float, today: date
    ) -> OptionQuote | None:
        best, best_key = None, None
        for q in cands:
            d = _abs_delta(q, spot, today)
            if d is None:
                continue
            miss = abs(d - target)
            if miss > self.cfg.delta_tolerance:
                continue
            # Closest to target delta; break ties with richer premium.
            key = (round(miss, 3), -q.bid)
            if best_key is None or key < best_key:
                best, best_key = q, key
        return best


def _abs_delta(q: OptionQuote, spot: float, today: date) -> float | None:
    if q.delta is not None:
        return abs(q.delta)
    if q.implied_vol:
        t = max(q.dte(today), 0) / 365
        return abs(bs_delta(q.type, spot, q.strike, t, q.implied_vol))
    return None


def _sell_limit(q: OptionQuote) -> float:
    """Ask for the mid, rounded down to a valid tick, but never below the bid."""
    return max(round_to_tick(q.mid, up=False), round_to_tick(q.bid, up=True))
