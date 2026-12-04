"""Tiger Brokers adapter, built on the official ``tigeropen`` SDK.

Install with ``pip install tigeropen``. Credentials come from the
``tiger_openapi_config.properties`` file you download from the Tiger Open API
developer page (it holds your tiger_id, account and private key). Point
``tiger_props_path`` at the folder containing it.

Only US equity options are supported.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..models import Account, Fill, OptionPosition, OptionQuote, OptionType, StockPosition
from ..occ import format_occ, parse_occ
from .base import Broker

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")


def tiger_identifier(occ: str) -> str:
    """Tiger writes option identifiers with the root padded to six characters."""
    root, exp, type_, strike = parse_occ(occ)
    return format_occ(root.ljust(6), exp, type_, strike)


def _num(v, default: float = 0.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(f) or math.isinf(f) else f


class TigerBroker(Broker):
    def __init__(self, props_path: str = ".", account: str | None = None,
                 quote_client=None, trade_client=None):
        """Pass ``quote_client``/``trade_client`` to inject fakes in tests."""
        if quote_client is None or trade_client is None:
            from tigeropen.quote.quote_client import QuoteClient
            from tigeropen.tiger_open_config import TigerOpenClientConfig
            from tigeropen.trade.trade_client import TradeClient

            config = TigerOpenClientConfig(props_path=props_path)
            if account:
                config.account = account
            quote_client = quote_client or QuoteClient(config)
            trade_client = trade_client or TradeClient(config)
            account = account or config.account
        self.quote = quote_client
        self.trade = trade_client
        self.account = account

    # ------------------------------------------------------------------ clock

    def today(self) -> date:
        return datetime.now(NY).date()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def is_market_open(self) -> bool:
        for m in self.quote.get_market_status("US") or []:
            if getattr(m, "market", "US") == "US":
                return getattr(m, "trading_status", "") == "TRADING"
        return False

    # ---------------------------------------------------------------- account

    def get_account(self) -> Account:
        try:
            pa = self.trade.get_prime_assets(account=self.account)
            seg = pa.segments["S"]
            cash = _num(seg.cash_balance)
            return Account(
                cash=cash,
                buying_power=_num(seg.cash_available_for_trade, cash),
                equity=_num(seg.net_liquidation, cash),
            )
        except Exception as e:  # classic (non-prime) accounts
            log.debug("prime assets unavailable (%s); falling back to get_assets", e)
            s = self.trade.get_assets(account=self.account)[0].summary
            cash = _num(s.cash)
            return Account(cash=cash, buying_power=_num(s.available_funds, cash),
                           equity=_num(s.net_liquidation, cash))

    def get_positions(self):
        stocks: dict[str, StockPosition] = {}
        for p in self.trade.get_positions(account=self.account, sec_type="STK", market="US") or []:
            qty = int(_num(p.quantity))
            if qty:
                stocks[p.contract.symbol] = StockPosition(p.contract.symbol, qty, _num(p.average_cost))

        opts: list[OptionPosition] = []
        for p in self.trade.get_positions(account=self.account, sec_type="OPT", market="US") or []:
            qty = int(_num(p.quantity))
            if not qty:
                continue
            c = p.contract
            exp = datetime.strptime(str(c.expiry).replace("-", ""), "%Y%m%d").date()
            type_ = OptionType.CALL if str(c.put_call).upper().startswith("C") else OptionType.PUT
            strike = _num(c.strike)
            occ = format_occ(c.symbol, exp, type_, strike)
            opts.append(OptionPosition(occ, c.symbol, type_, strike, exp, qty,
                                       self._option_entry_price(p, qty)))
        return stocks, opts

    @staticmethod
    def _option_entry_price(p, qty: int) -> float:
        """Premium per share at entry.

        Derived from market value minus unrealised P&L, which doesn't depend
        on whether ``average_cost`` is quoted per share or per contract.
        """
        mult = _num(getattr(p.contract, "multiplier", 100), 100) or 100
        mv, upl = getattr(p, "market_value", None), getattr(p, "unrealized_pnl", None)
        if mv is not None and upl is not None and not math.isnan(_num(mv, math.nan)):
            cost = _num(mv) - _num(upl)
            per_share = cost / (qty * mult)
            if per_share > 0:
                return per_share
        avg = abs(_num(p.average_cost))
        # Fallback heuristic: a per-contract figure is ~100x the market price.
        mp = _num(getattr(p, "market_price", 0))
        if mp > 0 and avg > mp * mult / 4:
            return avg / mult
        return avg

    # ------------------------------------------------------------ market data

    def get_stock_prices(self, symbols):
        df = self.quote.get_stock_briefs(symbols)
        out = {}
        for row in df.to_dict("records") if df is not None else []:
            price = _num(row.get("latest_price"))
            if price > 0:
                out[row["symbol"]] = price
        return out

    def get_option_chain(self, underlying, type_, exp_from, exp_to):
        exps = self.quote.get_option_expirations(symbols=[underlying], market="US")
        dates = sorted(
            d for d in (exps["date"].tolist() if exps is not None and len(exps) else [])
            if exp_from <= date.fromisoformat(d) <= exp_to
        )
        out = []
        for d in dates:
            df = self.quote.get_option_chain(underlying, d, return_greek_value=True, market="US")
            for row in df.to_dict("records") if df is not None else []:
                q = _row_to_quote(row)
                if q and q.type is type_:
                    out.append(q)
        return out

    def get_option_quotes(self, symbols):
        if not symbols:
            return {}
        df = self.quote.get_option_briefs([tiger_identifier(s) for s in symbols], market="US")
        out = {}
        for row in df.to_dict("records") if df is not None else []:
            q = _row_to_quote(row)
            if q:
                out[q.symbol] = q
        return out

    # ----------------------------------------------------------------- orders

    def pending_underlyings(self) -> set[str]:
        orders = self.trade.get_open_orders(account=self.account, market="US") or []
        return {o.contract.symbol for o in orders if getattr(o, "contract", None)}

    def submit_option_order(self, option_symbol, side, qty, limit_price, intent):
        from tigeropen.common.util.contract_utils import option_contract
        from tigeropen.common.util.order_utils import limit_order

        contract = option_contract(tiger_identifier(option_symbol))
        order = limit_order(self.account, contract, side.upper(), qty, round(limit_price, 2))
        oid = self.trade.place_order(order)
        return str(oid if oid is not None else getattr(order, "id", ""))

    def get_option_fills(self, since):
        # Tiger needs a bounded window; cap the look-back at 90 days.
        end = self.now()
        start = max(since, end - timedelta(days=90)) if since else end - timedelta(days=30)
        orders = self.trade.get_filled_orders(
            account=self.account, sec_type="OPT", market="US",
            start_time=int(start.timestamp() * 1000), end_time=int(end.timestamp() * 1000),
        ) or []
        fills = []
        for o in orders:
            filled = int(_num(getattr(o, "filled", 0)))
            price = _num(getattr(o, "avg_fill_price", 0))
            c = getattr(o, "contract", None)
            if filled <= 0 or price <= 0 or c is None:
                continue
            exp = datetime.strptime(str(c.expiry).replace("-", ""), "%Y%m%d").date()
            type_ = OptionType.CALL if str(c.put_call).upper().startswith("C") else OptionType.PUT
            occ = format_occ(c.symbol, exp, type_, _num(c.strike))
            fills.append(Fill(str(o.id), occ, c.symbol, str(o.action).lower(), filled, price))
        return fills


def _row_to_quote(row: dict) -> OptionQuote | None:
    ident = str(row.get("identifier") or "")
    try:
        under, exp, type_, strike = parse_occ(ident)
    except ValueError:
        return None
    ask = _num(row.get("ask_price"))
    if ask <= 0:
        return None
    delta = row.get("delta")
    iv = _num(row.get("implied_vol"), 0) or None
    oi = row.get("open_interest")
    return OptionQuote(
        symbol=format_occ(under, exp, type_, strike), underlying=under, type=type_,
        strike=strike, expiration=exp, bid=_num(row.get("bid_price")), ask=ask,
        delta=None if delta is None or math.isnan(_num(delta, math.nan)) else float(delta),
        implied_vol=iv, open_interest=int(_num(oi)) if oi is not None else None,
    )
