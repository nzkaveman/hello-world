"""Run the wheel against a synthetic price path with the paper broker.

Useful to sanity-check settings, not to predict returns: prices follow
geometric Brownian motion and options are priced at a constant implied vol.
"""

from __future__ import annotations

import logging
import math
import random
from dataclasses import dataclass, replace
from datetime import date, timedelta

from .bot import WheelBot
from .brokers.paper import PaperBroker
from .config import BotConfig
from .ledger import Ledger


@dataclass
class SimResult:
    start_equity: float
    end_equity: float
    buy_hold_equity: float
    premium_collected: float
    trades: int
    events: list[str]
    prices: dict[str, tuple[float, float]]  # sym -> (start, end)

    def summary(self) -> str:
        ret = self.end_equity / self.start_equity - 1
        bh = self.buy_hold_equity / self.start_equity - 1
        lines = [
            f"Start equity:      ${self.start_equity:,.2f}",
            f"End equity:        ${self.end_equity:,.2f}  ({ret:+.2%})",
            f"Buy & hold equity: ${self.buy_hold_equity:,.2f}  ({bh:+.2%})",
            f"Net premium:       ${self.premium_collected:,.2f}",
            f"Option orders:     {self.trades}",
        ]
        for s, (a, b) in self.prices.items():
            lines.append(f"{s}: {a:.2f} -> {b:.2f} ({b / a - 1:+.2%})")
        if self.events:
            lines.append("Expirations / assignments:")
            lines += [f"  {e}" for e in self.events]
        return "\n".join(lines)


def gbm_paths(
    start_prices: dict[str, float], days: int, drift: float, vol: float, seed: int | None
) -> list[dict[str, float]]:
    rng = random.Random(seed)
    dt = 1 / 252
    prices, out = dict(start_prices), []
    for _ in range(days):
        for s in prices:
            z = rng.gauss(0, 1)
            prices[s] *= math.exp((drift - 0.5 * vol * vol) * dt + vol * math.sqrt(dt) * z)
        out.append(dict(prices))
    return out


def simulate(
    cfg: BotConfig,
    cash: float = 100_000,
    start_price: float = 100.0,
    days: int = 252,
    drift: float = 0.07,
    vol: float = 0.25,
    seed: int | None = 1,
    start: date | None = None,
) -> SimResult:
    cfg = replace(cfg, dry_run=False)
    syms = cfg.strategy.symbols
    start = start or date(2025, 1, 6)
    start_prices = {s: start_price for s in syms}
    broker = PaperBroker(cash, start_prices, {s: vol for s in syms}, start=start)
    bot = WheelBot(broker, cfg, Ledger(None))
    start_equity = broker.equity()

    path = gbm_paths(start_prices, days, drift, vol, seed)
    d = start
    for prices in path:
        bot.run_once()
        d += timedelta(days=1)
        while d.weekday() >= 5:  # trading days only
            d += timedelta(days=1)
        broker.advance(d, prices)
    bot.run_once()  # final mark

    # Buy & hold the same share count the wheel would hold once assigned.
    sc = cfg.strategy
    shares = min(cash * sc.max_allocation_per_symbol / start_price, sc.max_contracts_per_symbol * 100)
    bh = cash + sum(shares * (path[-1][s] - start_price) for s in syms)
    premium = sum(bot.ledger.data["symbols"].get(s, {}).get("total_premium", 0.0) for s in syms)
    return SimResult(
        start_equity=start_equity,
        end_equity=broker.equity(),
        buy_hold_equity=bh,
        premium_collected=premium,
        trades=len(broker.fills),
        events=broker.events,
        prices={s: (start_price, path[-1][s]) for s in syms},
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    print(simulate(BotConfig()).summary())
