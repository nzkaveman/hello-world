"""Command line entry point: ``python -m wheelbot {run,simulate}``."""

from __future__ import annotations

import argparse
import logging
import sys

from .config import load_config


def _broker(cfg):
    if cfg.broker == "tiger":
        from .brokers.tiger import TigerBroker

        return TigerBroker(cfg.tiger_props_path, cfg.tiger_account or None)
    if cfg.broker == "alpaca":
        from .brokers.alpaca import AlpacaBroker

        return AlpacaBroker(live=cfg.alpaca_live)
    from .brokers.paper import PaperBroker

    # A standalone paper broker has no market feed; it's for smoke tests.
    return PaperBroker(100_000, {s: 100.0 for s in cfg.strategy.symbols})


def check(broker, cfg) -> int:
    """Exercise every read the bot needs and report what works."""
    from datetime import timedelta

    from .models import OptionType

    sc = cfg.strategy
    ok = True

    def step(name, fn):
        nonlocal ok
        try:
            print(f"[ OK ] {name}: {fn()}")
        except Exception as e:  # report and keep going
            ok = False
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")

    def chain():
        today = broker.today()
        sym = sc.symbols[0]
        qs = broker.get_option_chain(sym, OptionType.PUT, today + timedelta(days=sc.min_dte),
                                     today + timedelta(days=sc.max_dte))
        if not qs:
            raise RuntimeError(f"no {sym} puts {sc.min_dte}-{sc.max_dte} DTE (option quote permission?)")
        with_delta = sum(q.delta is not None for q in qs)
        if not with_delta:
            raise RuntimeError(f"{len(qs)} puts but none have delta (greeks need option quote permission)")
        return f"{len(qs)} {sym} puts, {with_delta} with delta"

    step("market open", broker.is_market_open)
    step("account", broker.get_account)
    step("positions", lambda: "{} stock, {} option".format(*map(len, broker.get_positions())))
    step("open orders", broker.pending_underlyings)
    step("stock prices", lambda: broker.get_stock_prices(sc.symbols) or _raise("no prices returned"))
    step("option chain", chain)
    step("filled orders", lambda: f"{len(broker.get_option_fills(None))} option fills")
    print("All checks passed." if ok else "Some checks failed; fix those before running the bot.")
    return 0 if ok else 1


def _raise(msg):
    raise RuntimeError(msg)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="wheelbot", description="Wheel strategy options bot")
    p.add_argument("-c", "--config", help="TOML config file (see config.example.toml)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="trade against the configured broker")
    run.add_argument("--once", action="store_true", help="run a single cycle and exit")
    run.add_argument("--live-orders", action="store_true",
                     help="actually send orders (overrides dry_run = true in config)")

    sub.add_parser("check", help="test the broker connection and permissions; places no orders")

    sim = sub.add_parser("simulate", help="backtest on a synthetic price path")
    sim.add_argument("--days", type=int, default=252)
    sim.add_argument("--cash", type=float, default=100_000)
    sim.add_argument("--price", type=float, default=100.0)
    sim.add_argument("--drift", type=float, default=0.07, help="annual drift, e.g. 0.07")
    sim.add_argument("--vol", type=float, default=0.25, help="annual volatility, e.g. 0.25")
    sim.add_argument("--seed", type=int, default=1)

    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = load_config(args.config)

    if args.cmd == "simulate":
        from .simulate import simulate

        if not args.verbose:
            logging.getLogger("wheelbot").setLevel(logging.WARNING)
        res = simulate(cfg, cash=args.cash, start_price=args.price, days=args.days,
                       drift=args.drift, vol=args.vol, seed=args.seed)
        print(res.summary())
        return 0

    if args.cmd == "check":
        return check(_broker(cfg), cfg)

    from .bot import WheelBot

    if args.live_orders:
        cfg.dry_run = False
    if not cfg.dry_run and (cfg.broker == "tiger" or (cfg.broker == "alpaca" and cfg.alpaca_live)):
        logging.warning("real orders enabled on %s account", cfg.broker)
    bot = WheelBot(_broker(cfg), cfg)
    if args.once:
        bot.run_once()
    else:
        bot.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
