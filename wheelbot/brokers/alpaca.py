"""Alpaca broker adapter (REST, stdlib only).

Needs an options-enabled Alpaca account. Credentials come from the
``APCA_API_KEY_ID`` and ``APCA_API_SECRET_KEY`` environment variables.
Defaults to the paper-trading endpoint; pass ``live=True`` for real money.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from ..models import Account, Fill, OptionPosition, OptionQuote, OptionType, StockPosition
from ..occ import is_occ, parse_occ
from .base import Broker

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"
NY = ZoneInfo("America/New_York")


class AlpacaError(RuntimeError):
    pass


class AlpacaBroker(Broker):
    def __init__(
        self,
        key_id: str | None = None,
        secret: str | None = None,
        live: bool = False,
        option_feed: str = "indicative",  # "opra" with a paid data plan
        stock_feed: str = "iex",
        timeout: float = 20,
    ):
        self.key_id = key_id or os.environ.get("APCA_API_KEY_ID")
        self.secret = secret or os.environ.get("APCA_API_SECRET_KEY")
        if not self.key_id or not self.secret:
            raise AlpacaError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY")
        self.trade_url = LIVE_URL if live else PAPER_URL
        self.option_feed = option_feed
        self.stock_feed = stock_feed
        self.timeout = timeout

    # ------------------------------------------------------------------- http

    def _request(self, method: str, url: str, params: dict | None = None, body: dict | None = None):
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("APCA-API-KEY-ID", self.key_id)
        req.add_header("APCA-API-SECRET-KEY", self.secret)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise AlpacaError(f"{method} {url} -> {e.code}: {e.read().decode(errors='replace')}") from e
        return json.loads(raw) if raw else None

    def _trade(self, method, path, **kw):
        return self._request(method, self.trade_url + path, **kw)

    def _data(self, path, params):
        return self._request("GET", DATA_URL + path, params=params)

    # ----------------------------------------------------------------- broker

    def today(self) -> date:
        return datetime.now(NY).date()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def is_market_open(self) -> bool:
        return bool(self._trade("GET", "/v2/clock")["is_open"])

    def get_account(self) -> Account:
        a = self._trade("GET", "/v2/account")
        bp = a.get("options_buying_power") or a.get("buying_power") or a["cash"]
        return Account(cash=float(a["cash"]), buying_power=float(bp), equity=float(a["equity"]))

    def get_positions(self):
        stocks: dict[str, StockPosition] = {}
        opts: list[OptionPosition] = []
        for p in self._trade("GET", "/v2/positions"):
            qty = int(float(p["qty"]))
            avg = abs(float(p["avg_entry_price"]))
            if p.get("asset_class") == "us_option" or is_occ(p["symbol"]):
                under, exp, type_, strike = parse_occ(p["symbol"])
                opts.append(OptionPosition(p["symbol"], under, type_, strike, exp, qty, avg))
            else:
                stocks[p["symbol"]] = StockPosition(p["symbol"], qty, avg)
        return stocks, opts

    def get_stock_prices(self, symbols):
        r = self._data("/v2/stocks/trades/latest", {"symbols": ",".join(symbols), "feed": self.stock_feed})
        return {s: float(t["p"]) for s, t in (r.get("trades") or {}).items()}

    def _snapshots(self, path: str, params: dict) -> dict:
        out, token = {}, None
        while True:
            r = self._data(path, {**params, "feed": self.option_feed, "limit": 1000, "page_token": token})
            out.update(r.get("snapshots") or {})
            token = r.get("next_page_token")
            if not token:
                return out

    def get_option_chain(self, underlying, type_, exp_from, exp_to):
        snaps = self._snapshots(
            f"/v1beta1/options/snapshots/{underlying}",
            {"type": type_.value, "expiration_date_gte": exp_from.isoformat(),
             "expiration_date_lte": exp_to.isoformat()},
        )
        return [q for s, snap in snaps.items() if (q := _to_quote(s, snap))]

    def get_option_quotes(self, symbols):
        if not symbols:
            return {}
        snaps = self._snapshots("/v1beta1/options/snapshots", {"symbols": ",".join(symbols)})
        return {s: q for s, snap in snaps.items() if (q := _to_quote(s, snap))}

    def pending_underlyings(self) -> set[str]:
        out = set()
        for o in self._trade("GET", "/v2/orders", params={"status": "open", "limit": 500}):
            sym = o["symbol"]
            out.add(parse_occ(sym)[0] if is_occ(sym) else sym)
        return out

    def submit_option_order(self, option_symbol, side, qty, limit_price, intent):
        o = self._trade("POST", "/v2/orders", body={
            "symbol": option_symbol, "qty": str(qty), "side": side, "type": "limit",
            "limit_price": f"{limit_price:.2f}", "time_in_force": "day", "position_intent": intent,
        })
        return o["id"]

    def get_option_fills(self, since):
        params = {"status": "closed", "limit": 500, "direction": "asc"}
        if since:
            params["after"] = since.isoformat()
        fills = []
        for o in self._trade("GET", "/v2/orders", params=params):
            filled = int(float(o.get("filled_qty") or 0))
            if filled <= 0 or not is_occ(o["symbol"]) or not o.get("filled_avg_price"):
                continue
            fills.append(Fill(o["id"], o["symbol"], parse_occ(o["symbol"])[0], o["side"],
                              filled, float(o["filled_avg_price"])))
        return fills


def _to_quote(symbol: str, snap: dict) -> OptionQuote | None:
    quote = snap.get("latestQuote") or {}
    bid, ask = float(quote.get("bp") or 0), float(quote.get("ap") or 0)
    if ask <= 0:
        return None
    under, exp, type_, strike = parse_occ(symbol)
    greeks = snap.get("greeks") or {}
    return OptionQuote(
        symbol=symbol, underlying=under, type=type_, strike=strike, expiration=exp,
        bid=bid, ask=ask, delta=greeks.get("delta"), implied_vol=snap.get("impliedVolatility"),
    )
