from datetime import date, datetime

import pytest

from wheelbot.bot import WheelBot
from wheelbot.brokers.alpaca import AlpacaBroker, _to_quote
from wheelbot.brokers.paper import PaperBroker
from wheelbot.config import BotConfig, StrategyConfig, load_config
from wheelbot.ledger import Ledger
from wheelbot.models import Account, ActionKind, Fill, OptionPosition, OptionType, Snapshot, StockPosition
from wheelbot.occ import format_occ, parse_occ
from wheelbot.pricing import bs_delta, bs_price, round_to_tick
from wheelbot.simulate import simulate
from wheelbot.strategy import WheelStrategy

TODAY = date(2025, 1, 6)  # a Monday


def make_snap(broker: PaperBroker, symbols=("SPY",), pending=()) -> Snapshot:
    stocks, opts = broker.get_positions()
    return Snapshot(TODAY, broker.get_account(), stocks, opts,
                    broker.get_stock_prices(list(symbols)), set(pending))


# ---------------------------------------------------------------- primitives

def test_occ_round_trip():
    sym = format_occ("AAPL", date(2025, 1, 17), OptionType.PUT, 152.5)
    assert sym == "AAPL250117P00152500"
    assert parse_occ(sym) == ("AAPL", date(2025, 1, 17), OptionType.PUT, 152.5)


def test_put_call_parity_and_delta():
    s, k, t, v, r = 100, 95, 0.25, 0.3, 0.04
    import math
    c, p = bs_price(OptionType.CALL, s, k, t, v, r), bs_price(OptionType.PUT, s, k, t, v, r)
    assert c - p == pytest.approx(s - k * math.exp(-r * t), abs=1e-9)
    assert bs_delta(OptionType.CALL, s, k, t, v, r) - bs_delta(OptionType.PUT, s, k, t, v, r) == pytest.approx(1)


def test_round_to_tick():
    assert round_to_tick(1.234, up=False) == 1.23
    assert round_to_tick(1.231, up=True) == 1.24
    assert round_to_tick(3.47, up=False) == 3.45
    assert round_to_tick(3.47, up=True) == 3.50


# ------------------------------------------------------------------ strategy

def test_sells_cash_secured_put_when_flat():
    b = PaperBroker(100_000, {"SPY": 100.0}, start=TODAY)
    cfg = StrategyConfig(symbols=["SPY"], max_contracts_per_symbol=2)
    acts = WheelStrategy(cfg).decide(make_snap(b), b)
    assert len(acts) == 1
    a = acts[0]
    assert a.kind is ActionKind.SELL_PUT and a.qty == 2
    _, exp, type_, strike = parse_occ(a.option_symbol)
    q = b.get_option_quotes([a.option_symbol])[a.option_symbol]
    assert type_ is OptionType.PUT and strike < 100
    assert abs(abs(q.delta) - cfg.put_delta) <= cfg.delta_tolerance
    assert cfg.min_dte <= (exp - TODAY).days <= cfg.max_dte
    assert q.bid <= a.limit_price <= q.ask


def test_put_size_respects_allocation_and_buying_power():
    b = PaperBroker(30_000, {"SPY": 100.0}, start=TODAY)
    cfg = StrategyConfig(symbols=["SPY"], max_contracts_per_symbol=10, max_allocation_per_symbol=0.5)
    (a,) = WheelStrategy(cfg).decide(make_snap(b), b)
    strike = parse_occ(a.option_symbol)[3]
    assert a.qty * strike * 100 <= 15_000

    b2 = PaperBroker(5_000, {"SPY": 100.0}, start=TODAY)  # can't secure a 100 strike
    assert WheelStrategy(StrategyConfig(symbols=["SPY"], max_allocation_per_symbol=1.0)).decide(make_snap(b2), b2) == []


def test_buying_power_shared_across_symbols():
    b = PaperBroker(12_000, {"AAA": 100.0, "BBB": 100.0}, start=TODAY)
    cfg = StrategyConfig(symbols=["AAA", "BBB"], max_allocation_per_symbol=1.0)
    acts = WheelStrategy(cfg).decide(make_snap(b, ("AAA", "BBB")), b)
    assert len(acts) == 1  # only one ~$9.5k put fits in $12k


def test_skips_symbol_with_pending_order():
    b = PaperBroker(100_000, {"SPY": 100.0}, start=TODAY)
    assert WheelStrategy(StrategyConfig(symbols=["SPY"])).decide(make_snap(b, pending={"SPY"}), b) == []


def test_covered_call_above_cost_basis():
    b = PaperBroker(100_000, {"SPY": 100.0}, start=TODAY)
    b.stocks["SPY"] = [200, 105.0]
    cfg = StrategyConfig(symbols=["SPY"], call_strike_floor="cost", delta_tolerance=0.3)
    acts = WheelStrategy(cfg).decide(make_snap(b), b)
    assert [a.kind for a in acts] == [ActionKind.SELL_CALL]
    assert acts[0].qty == 2
    assert parse_occ(acts[0].option_symbol)[3] >= 105


def test_adjusted_floor_uses_cycle_premium():
    s = WheelStrategy(StrategyConfig(call_strike_floor="adjusted"))
    assert s._call_floor(105.0, 100, 300.0) == pytest.approx(102.0)
    assert WheelStrategy(StrategyConfig(call_strike_floor="none"))._call_floor(105.0, 100, 0) == 0


def test_take_profit_closes_and_blocks_new_opens():
    b = PaperBroker(100_000, {"SPY": 100.0}, start=TODAY)
    occ = format_occ("SPY", date(2025, 2, 7), OptionType.PUT, 90)
    b.options[occ] = [-1, 5.00]  # sold for $5, now worth far less
    acts = WheelStrategy(StrategyConfig(symbols=["SPY"])).decide(make_snap(b), b)
    assert len(acts) == 1
    assert acts[0].kind is ActionKind.BUY_TO_CLOSE and acts[0].option_symbol == occ and acts[0].qty == 1


def test_holds_short_that_has_not_hit_target():
    b = PaperBroker(100_000, {"SPY": 100.0}, start=TODAY)
    occ = format_occ("SPY", date(2025, 2, 7), OptionType.PUT, 97)
    b.options[occ] = [-1, b.get_option_quotes([occ])[occ].mid]
    assert WheelStrategy(StrategyConfig(symbols=["SPY"])).decide(make_snap(b), b) == []


# -------------------------------------------------------------- paper broker

def test_paper_assignment_and_call_away():
    b = PaperBroker(20_000, {"SPY": 100.0}, start=TODAY)
    put = format_occ("SPY", date(2025, 1, 10), OptionType.PUT, 98)
    q = b.get_option_quotes([put])[put]
    b.submit_option_order(put, "sell", 1, q.bid, "sell_to_open")
    assert b.get_account().buying_power == pytest.approx(20_000 + q.bid * 100 - 9_800)
    b.advance(date(2025, 1, 10), {"SPY": 95.0})
    assert b.stocks["SPY"] == [100, 98.0]
    assert b.cash == pytest.approx(20_000 + q.bid * 100 - 9_800)

    call = format_occ("SPY", date(2025, 1, 17), OptionType.CALL, 99)
    b.submit_option_order(call, "sell", 1, b.get_option_quotes([call])[call].bid, "sell_to_open")
    b.advance(date(2025, 1, 17), {"SPY": 101.0})
    assert "SPY" not in b.stocks and not b.options


def test_paper_rejects_off_market_limit():
    b = PaperBroker(20_000, {"SPY": 100.0}, start=TODAY)
    put = format_occ("SPY", date(2025, 1, 17), OptionType.PUT, 98)
    with pytest.raises(RuntimeError):
        b.submit_option_order(put, "sell", 1, 50.0, "sell_to_open")


# -------------------------------------------------------------- ledger & bot

def test_ledger_cycle_reset_and_dedupe(tmp_path):
    led = Ledger(tmp_path / "l.json")
    f = Fill("1", "SPY250117P00095000", "SPY", "sell", 1, 1.50)
    led.record_fills([f, f], datetime(2025, 1, 6))
    led.record_fills([Fill("2", "SPY250117P00095000", "SPY", "buy", 1, 0.50)], datetime(2025, 1, 7))
    assert led.cycle_premium("SPY") == pytest.approx(100.0)
    led.observe_shares("SPY", 100)
    led.observe_shares("SPY", 0)  # called away
    assert led.cycle_premium("SPY") == 0
    led.save()
    again = Ledger(tmp_path / "l.json")
    assert again.data["symbols"]["SPY"]["total_premium"] == pytest.approx(100.0)
    assert again.data["symbols"]["SPY"]["cycles_completed"] == 1


def test_bot_dry_run_sends_nothing():
    b = PaperBroker(100_000, {"SPY": 100.0}, start=TODAY)
    acts = WheelBot(b, BotConfig(dry_run=True), Ledger(None)).run_once()
    assert acts and not b.options and not b.fills


def test_bot_live_records_premium():
    b = PaperBroker(100_000, {"SPY": 100.0}, start=TODAY)
    bot = WheelBot(b, BotConfig(dry_run=False), Ledger(None))
    bot.run_once()
    assert len(b.options) == 1
    assert bot.ledger.cycle_premium("SPY") > 0


def test_simulation_is_deterministic():
    r1 = simulate(BotConfig(), days=60, seed=3)
    r2 = simulate(BotConfig(), days=60, seed=3)
    assert r1.end_equity == r2.end_equity and r1.trades > 0 and r1.premium_collected > 0


# -------------------------------------------------------------------- config

def test_example_config_loads():
    cfg = load_config("config.example.toml")
    assert cfg.dry_run and cfg.strategy.symbols


def test_unknown_config_key_rejected(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[strategy]\nput_delt = 0.3\n')
    with pytest.raises(ValueError, match="unknown"):
        load_config(p)


# -------------------------------------------------------------------- alpaca

class FakeAlpaca(AlpacaBroker):
    def __init__(self, responses):
        super().__init__("k", "s")
        self.responses, self.calls = responses, []

    def _request(self, method, url, params=None, body=None):
        self.calls.append((method, url, params, body))
        for key, val in self.responses.items():
            if url.endswith(key):
                return val
        raise AssertionError(url)


def test_alpaca_positions_and_quotes():
    fake = FakeAlpaca({
        "/v2/positions": [
            {"symbol": "SPY", "qty": "100", "avg_entry_price": "98.5", "asset_class": "us_equity"},
            {"symbol": "SPY250117C00105000", "qty": "-1", "avg_entry_price": "1.2", "asset_class": "us_option"},
        ],
    })
    stocks, opts = fake.get_positions()
    assert stocks["SPY"] == StockPosition("SPY", 100, 98.5)
    assert opts[0] == OptionPosition("SPY250117C00105000", "SPY", OptionType.CALL, 105, date(2025, 1, 17), -1, 1.2)

    q = _to_quote("SPY250117P00095000", {"latestQuote": {"bp": 1.1, "ap": 1.2}, "greeks": {"delta": -0.3}})
    assert q.mid == pytest.approx(1.15) and q.delta == -0.3
    assert _to_quote("SPY250117P00095000", {"latestQuote": {"bp": 0, "ap": 0}}) is None


def test_alpaca_order_payload():
    fake = FakeAlpaca({"/v2/orders": {"id": "abc"}})
    assert fake.submit_option_order("SPY250117P00095000", "sell", 2, 1.15, "sell_to_open") == "abc"
    _, _, _, body = fake.calls[0]
    assert body == {"symbol": "SPY250117P00095000", "qty": "2", "side": "sell", "type": "limit",
                    "limit_price": "1.15", "time_in_force": "day", "position_intent": "sell_to_open"}


def test_check_command_passes_on_paper_broker(capsys):
    from wheelbot.__main__ import main

    assert main(["check"]) == 0
    assert "All checks passed." in capsys.readouterr().out
