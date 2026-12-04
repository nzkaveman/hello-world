"""Bot configuration, loaded from a TOML file."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


@dataclass
class StrategyConfig:
    # Underlyings to run the wheel on.
    symbols: list[str] = field(default_factory=lambda: ["SPY"])

    # Contract selection
    put_delta: float = 0.30  # target |delta| for cash-secured puts
    call_delta: float = 0.30  # target delta for covered calls
    delta_tolerance: float = 0.10  # accept |delta - target| up to this
    min_dte: int = 21
    max_dte: int = 45
    min_premium: float = 0.10  # minimum bid per share
    max_spread_pct: float = 0.25  # max (ask-bid)/mid
    min_open_interest: int = 0
    min_annual_yield: float = 0.0  # premium/collateral annualised, e.g. 0.10 = 10%

    # Position management
    take_profit_pct: float = 0.50  # buy back once 50% of premium is captured
    close_at_dte: int = 0  # also buy back when this few days remain (0 = let expire)

    # Covered call strike floor: never sell a call below cost basis.
    # "adjusted" lowers the basis by net premium collected on that symbol.
    call_strike_floor: str = "adjusted"  # "adjusted" | "cost" | "none"

    # Risk
    max_contracts_per_symbol: int = 1
    max_allocation_per_symbol: float = 0.25  # fraction of equity securing puts/shares
    cash_reserve: float = 0.0  # dollars never committed


@dataclass
class BotConfig:
    broker: str = "paper"  # "paper" | "alpaca" | "tiger"
    dry_run: bool = True  # log actions without sending orders
    interval_seconds: int = 900
    ledger_path: str = "wheel_ledger.json"
    alpaca_live: bool = False  # False = Alpaca paper account
    tiger_props_path: str = "."  # folder holding tiger_openapi_config.properties
    tiger_account: str = ""  # override the account in the properties file
    strategy: StrategyConfig = field(default_factory=StrategyConfig)


def _build(cls, data: dict):
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"unknown {cls.__name__} keys: {sorted(unknown)}")
    return cls(**data)


def load_config(path: str | Path | None) -> BotConfig:
    if path is None:
        return BotConfig()
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    strat = _build(StrategyConfig, raw.pop("strategy", {}))
    cfg = _build(BotConfig, {**raw, "strategy": strat})
    validate(cfg)
    return cfg


def validate(cfg: BotConfig) -> None:
    s = cfg.strategy
    if cfg.broker not in ("paper", "alpaca", "tiger"):
        raise ValueError("broker must be 'paper', 'alpaca' or 'tiger'")
    if not s.symbols:
        raise ValueError("strategy.symbols must not be empty")
    if not (0 < s.put_delta < 1 and 0 < s.call_delta < 1):
        raise ValueError("deltas must be between 0 and 1")
    if s.min_dte > s.max_dte:
        raise ValueError("min_dte must be <= max_dte")
    if not 0 < s.take_profit_pct <= 1:
        raise ValueError("take_profit_pct must be in (0, 1]")
    if s.call_strike_floor not in ("adjusted", "cost", "none"):
        raise ValueError("call_strike_floor must be adjusted, cost or none")
    if not 0 < s.max_allocation_per_symbol <= 1:
        raise ValueError("max_allocation_per_symbol must be in (0, 1]")
