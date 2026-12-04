"""TigerBroker against fake tigeropen clients (no network, no credentials)."""

from datetime import date, datetime, timezone
from types import SimpleNamespace as NS

import pytest

pd = pytest.importorskip("pandas")

from wheelbot.bot import WheelBot  # noqa: E402
from wheelbot.brokers.tiger import TigerBroker, tiger_identifier  # noqa: E402
from wheelbot.config import BotConfig, StrategyConfig  # noqa: E402
from wheelbot.ledger import Ledger  # noqa: E402
from wheelbot.models import OptionType  # noqa: E402


def contract(symbol, expiry=None, strike=None, put_call=None):
    return NS(symbol=symbol, expiry=expiry, strike=strike, put_call=put_call, multiplier=100)


class FakeQuote:
    def __init__(self, open_=True):
        self.open = open_

    def get_market_status(self, market):
        return [NS(market="US", trading_status="TRADING" if self.open else "CLOSED")]

    def get_stock_briefs(self, symbols):
        return pd.DataFrame([{"symbol": "SPY", "latest_price": 100.0}])

    def get_option_expirations(self, symbols, market):
        return pd.DataFrame({"symbol": ["SPY"] * 3, "date": ["2025-01-10", "2025-02-07", "2025-04-17"]})

    def get_option_chain(self, symbol, expiry, return_greek_value=None, market=None):
        rows = []
        y = expiry[2:4] + expiry[5:7] + expiry[8:10]
        for k, put_delta in [(90, -0.12), (95, -0.28), (100, -0.50)]:
            for cp, delta in (("P", put_delta), ("C", 1 + put_delta)):
                rows.append({
                    "identifier": f"SPY   {y}{cp}{k * 1000:08d}", "symbol": "SPY", "strike": float(k),
                    "put_call": "PUT" if cp == "P" else "CALL", "bid_price": 1.50, "ask_price": 1.60,
                    "delta": delta, "implied_vol": 0.25, "open_interest": 500,
                })
        rows.append({"identifier": "SPY   250207P00080000", "bid_price": float("nan"),
                     "ask_price": float("nan"), "delta": float("nan")})  # no market -> dropped
        return pd.DataFrame(rows)

    def get_option_briefs(self, identifiers, market=None):
        return pd.DataFrame([{"identifier": i, "bid_price": 0.20, "ask_price": 0.25} for i in identifiers])


class FakeTrade:
    def __init__(self, stocks=(), options=(), open_orders=(), filled=()):
        self.stocks, self.options = list(stocks), list(options)
        self.open_orders, self.filled = list(open_orders), list(filled)
        self.placed = []

    def get_prime_assets(self, account=None):
        seg = NS(cash_balance=50_000.0, cash_available_for_trade=40_000.0, net_liquidation=60_000.0)
        return NS(segments={"S": seg})

    def get_positions(self, account=None, sec_type="STK", market=None):
        return self.stocks if sec_type == "STK" else self.options

    def get_open_orders(self, account=None, market=None):
        return self.open_orders

    def get_filled_orders(self, **kw):
        self.filled_kw = kw
        return self.filled

    def place_order(self, order):
        self.placed.append(order)
        return 12345


def broker(**kw):
    return TigerBroker(account="DU123", quote_client=FakeQuote(), trade_client=FakeTrade(**kw))


def test_identifier_padding():
    assert tiger_identifier("SPY250117P00095000") == "SPY   250117P00095000"


def test_account_and_market_status():
    b = broker()
    a = b.get_account()
    assert (a.cash, a.buying_power, a.equity) == (50_000, 40_000, 60_000)
    assert b.is_market_open()
    assert not TigerBroker(account="x", quote_client=FakeQuote(False), trade_client=FakeTrade()).is_market_open()


def test_account_falls_back_to_classic_assets():
    t = FakeTrade()
    t.get_prime_assets = lambda account=None: (_ for _ in ()).throw(RuntimeError("not prime"))
    t.get_assets = lambda account=None: [NS(summary=NS(cash=10.0, available_funds=8.0, net_liquidation=12.0))]
    a = TigerBroker(account="x", quote_client=FakeQuote(), trade_client=t).get_account()
    assert (a.cash, a.buying_power, a.equity) == (10, 8, 12)


def test_positions_and_short_option_entry_price():
    short_put = NS(contract=contract("SPY", "20250207", 95.0, "PUT"), quantity=-2, average_cost=999,
                   market_price=0.40, market_value=-80.0, unrealized_pnl=220.0)
    stock = NS(contract=contract("AAPL"), quantity=100, average_cost=150.25)
    stocks, opts = broker(stocks=[stock], options=[short_put]).get_positions()
    assert stocks["AAPL"].qty == 100 and stocks["AAPL"].avg_price == 150.25
    (o,) = opts
    assert o.symbol == "SPY250207P00095000" and o.qty == -2 and o.type is OptionType.PUT
    assert o.avg_price == pytest.approx(1.50)  # (-80 - 220) / (-2 * 100)


def test_entry_price_fallback_detects_per_contract_cost():
    p = NS(contract=contract("SPY"), average_cost=150.0, market_price=1.2, market_value=None, unrealized_pnl=None)
    assert TigerBroker._option_entry_price(p, -1) == pytest.approx(1.50)
    p.average_cost = 1.5
    assert TigerBroker._option_entry_price(p, -1) == pytest.approx(1.50)


def test_chain_filters_expiry_and_type_and_drops_empty_quotes():
    chain = broker().get_option_chain("SPY", OptionType.PUT, date(2025, 1, 27), date(2025, 2, 20))
    assert {q.expiration for q in chain} == {date(2025, 2, 7)}
    assert all(q.type is OptionType.PUT for q in chain) and len(chain) == 3
    assert chain[0].symbol == "SPY250207P00090000" and chain[0].open_interest == 500


def test_pending_and_fills():
    filled = [NS(id=7, action="SELL", filled=1, avg_fill_price=1.55,
                 contract=contract("SPY", "2025-02-07", 95.0, "PUT")),
              NS(id=8, action="BUY", filled=0, avg_fill_price=0, contract=contract("SPY", "20250207", 95.0, "PUT"))]
    b = broker(open_orders=[NS(contract=contract("AAPL"))], filled=filled)
    assert b.pending_underlyings() == {"AAPL"}
    (f,) = b.get_option_fills(datetime(2025, 1, 1, tzinfo=timezone.utc))
    assert (f.order_id, f.option_symbol, f.side, f.qty, f.price) == ("7", "SPY250207P00095000", "sell", 1, 1.55)
    assert b.trade.filled_kw["start_time"] < b.trade.filled_kw["end_time"]


def test_order_uses_tigeropen_limit_order():
    pytest.importorskip("tigeropen")
    b = broker()
    assert b.submit_option_order("SPY250207P00095000", "sell", 1, 1.55, "sell_to_open") == "12345"
    (o,) = b.trade.placed
    assert (o.action, o.order_type, o.quantity, o.limit_price, o.account) == ("SELL", "LMT", 1, 1.55, "DU123")
    c = o.contract
    assert (c.symbol, c.sec_type, c.strike, c.put_call) == ("SPY", "OPT", 95.0, "PUT")
    assert str(c.expiry).replace("-", "") == "20250207"


def test_full_cycle_sells_put_through_tiger(monkeypatch):
    b = broker()
    monkeypatch.setattr(b, "today", lambda: date(2025, 1, 6))
    cfg = BotConfig(broker="tiger", dry_run=True, strategy=StrategyConfig(symbols=["SPY"]))
    (a,) = WheelBot(b, cfg, Ledger(None)).run_once()
    assert a.option_symbol == "SPY250207P00095000"  # the 0.28-delta put
    assert a.limit_price == 1.55 and a.qty == 1
