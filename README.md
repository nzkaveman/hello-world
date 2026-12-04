# hello-world
Thank you github!

Hey this is cool didn't know you can meaningfully edit using the web app

# blah blah this is like a comment

/*
how about this?
blah blah
*/


---

# Wheel strategy options bot

`wheelbot/` is a small, dependency-free Python (3.11+) bot that runs the
**wheel** on a list of underlyings:

1. **No shares:** sell a cash-secured put (about 30 delta, 21–45 DTE).
2. **Assigned:** you now own 100 shares per contract, so sell covered calls
   against every lot, never below your cost basis. By default the basis is
   lowered by the premium collected this cycle.
3. **Called away:** back to step 1.

Every cycle it also buys back any short option that has captured
`take_profit_pct` (default 50%) of its premium. The next cycle then opens a
fresh contract.

## Quick start

```bash
# Backtest on a synthetic price path (no account needed)
python3 -m wheelbot simulate --days 252 --drift 0.07 --vol 0.25 --seed 1

# Alpaca paper account, one cycle, log what it *would* do
cp config.example.toml config.toml
export APCA_API_KEY_ID=...  APCA_API_SECRET_KEY=...
python3 -m wheelbot -c config.toml run --once

# Actually place orders (still on the paper account unless alpaca_live = true)
python3 -m wheelbot -c config.toml run --live-orders
```

`run` loops every `interval_seconds` and does nothing while the market is
closed. Run it under cron, systemd or tmux. Tests: `python3 -m pytest`.

## Safety defaults

- `dry_run = true`: orders are only logged until you pass `--live-orders`.
- `alpaca_live = false`: Alpaca's paper endpoint unless you opt in.
- Puts are only sold when the full strike × 100 fits in options buying power
  (minus `cash_reserve`) and within `max_allocation_per_symbol` of equity.
- At most `max_contracts_per_symbol` puts are open per symbol.
- A symbol with an open, unfilled order is skipped, so orders never stack.
- Limit orders only: mid price rounded to a valid tick, never through the bid
  or ask.

## Layout

| File | Purpose |
| --- | --- |
| `wheelbot/strategy.py` | Pure decision logic: snapshot in, actions out |
| `wheelbot/bot.py` | One cycle: gather state, sync ledger, decide, place orders |
| `wheelbot/brokers/alpaca.py` | Alpaca REST adapter (options snapshots with greeks, orders) |
| `wheelbot/brokers/paper.py` | Simulated broker: Black-Scholes quotes, assignment at expiry |
| `wheelbot/ledger.py` | Premium ledger (JSON) for the adjusted cost basis |
| `wheelbot/simulate.py` | Synthetic backtest (GBM prices, constant IV) |
| `config.example.toml` | Every setting, with comments |

## Limitations (read before risking money)

- The simulator prices options at a constant implied volatility on a random
  walk. It checks mechanics, not profitability; real IV, skew and gaps differ.
- There is no rolling logic for options that go in the money. The bot holds
  them to expiry and takes assignment, which is the wheel's design.
- There is no earnings or dividend awareness, so early assignment on calls
  around ex-dividend dates is possible.
- Unfilled day orders are not re-priced; they expire at the close and the bot
  tries again the next day.
- The wheel carries the full downside of owning the stock. This is not
  financial advice.
