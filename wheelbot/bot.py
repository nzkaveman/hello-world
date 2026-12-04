"""Runs one decision cycle (or a loop of them) against a broker."""

from __future__ import annotations

import logging
import time
from datetime import timedelta

from .brokers.base import Broker
from .config import BotConfig
from .ledger import Ledger
from .models import Action, ActionKind, Snapshot
from .strategy import WheelStrategy

log = logging.getLogger(__name__)

_ORDER = {
    ActionKind.SELL_PUT: ("sell", "sell_to_open"),
    ActionKind.SELL_CALL: ("sell", "sell_to_open"),
    ActionKind.BUY_TO_CLOSE: ("buy", "buy_to_close"),
}


class WheelBot:
    def __init__(self, broker: Broker, cfg: BotConfig, ledger: Ledger | None = None):
        self.broker = broker
        self.cfg = cfg
        self.ledger = ledger or Ledger(cfg.ledger_path)
        self.strategy = WheelStrategy(cfg.strategy)

    def snapshot(self) -> Snapshot:
        b = self.broker
        stocks, options = b.get_positions()
        return Snapshot(
            today=b.today(),
            account=b.get_account(),
            stocks=stocks,
            options=options,
            prices=b.get_stock_prices(self.cfg.strategy.symbols),
            pending=b.pending_underlyings(),
        )

    def sync_ledger(self, snap: Snapshot) -> None:
        now = self.broker.now()
        since = self.ledger.last_fill_check
        # Overlap the window a little; fills are de-duplicated by order id.
        fills = self.broker.get_option_fills(since - timedelta(hours=1) if since else None)
        n = self.ledger.record_fills(fills, now)
        if n:
            log.info("recorded %d new option fill(s)", n)
        for sym in self.cfg.strategy.symbols:
            stock = snap.stocks.get(sym)
            self.ledger.observe_shares(sym, stock.qty if stock else 0)

    def run_once(self) -> list[Action]:
        if not self.broker.is_market_open():
            log.info("market closed; nothing to do")
            return []
        snap = self.snapshot()
        self.sync_ledger(snap)
        actions = self.strategy.decide(snap, self.broker, self.ledger.cycle_premium)
        if not actions:
            log.info("no actions this cycle")
        for a in actions:
            side, intent = _ORDER[a.kind]
            tag = "DRY-RUN" if self.cfg.dry_run else "ORDER"
            log.info("%s %s %d %s @ %.2f  (%s)", tag, intent, a.qty, a.option_symbol, a.limit_price, a.reason)
            if self.cfg.dry_run:
                continue
            try:
                oid = self.broker.submit_option_order(a.option_symbol, side, a.qty, a.limit_price, intent)
                log.info("submitted order %s", oid)
            except Exception:
                log.exception("order failed for %s", a.option_symbol)
        if not self.cfg.dry_run:
            # Pick up immediate fills so the ledger is current.
            self.sync_ledger(self.snapshot())
        self.ledger.save()
        return actions

    def run_forever(self) -> None:
        log.info("starting wheel bot: symbols=%s dry_run=%s", self.cfg.strategy.symbols, self.cfg.dry_run)
        while True:
            try:
                self.run_once()
            except Exception:
                log.exception("cycle failed")
            time.sleep(self.cfg.interval_seconds)
