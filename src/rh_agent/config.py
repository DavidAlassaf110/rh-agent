"""Load risk limits, strategy settings and environment variables."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

ROOT = Path(os.environ.get("RH_AGENT_HOME", Path.cwd()))


class TradingWindow(BaseModel):
    start: str = "09:45"
    end: str = "15:45"
    tz: str = "America/New_York"


class RiskLimits(BaseModel):
    mode: Literal["shadow", "live"] = "shadow"
    paper_equity: float = 1000.0
    risk_per_trade_pct: float = 0.01
    max_position_pct: float = 0.20
    max_positions: int = 5
    fractional_shares: bool = False
    max_orders_per_day: int = 6
    max_daily_loss_usd: float = 30.0
    max_drawdown_pct: float = 0.15
    min_price: float = 5.0
    max_spread_pct: float = 0.005
    max_limit_deviation_pct: float = 0.01
    stale_order_minutes: int = 10
    require_stop: bool = True
    max_stop_distance_pct: float = 0.08
    min_reward_risk: float = 1.5
    earnings_blackout_days: int = 3
    allowed_symbols: list[str] = Field(default_factory=list)
    blocked_symbols: list[str] = Field(default_factory=list)
    trading_window: TradingWindow = Field(default_factory=TradingWindow)
    max_consecutive_errors: int = 3


class SignalCfg(BaseModel):
    type: str = "rsi_mean_reversion"
    rsi_period: int = 14
    entry_rsi_below: float = 32
    trend_sma: int = 200
    min_bars: int = 210


class ExitCfg(BaseModel):
    stop_pct: float = 0.05
    target_pct: float = 0.08
    max_hold_days: int = 10


class LLMCfg(BaseModel):
    enabled: bool = True
    model: str = "claude-sonnet-5-5"
    max_tokens: int = 2000
    filings_lookback_days: int = 14


class ScheduleCfg(BaseModel):
    interval_minutes: int = 15


class Strategy(BaseModel):
    name: str
    universe: list[str]
    signal: SignalCfg = Field(default_factory=SignalCfg)
    exit: ExitCfg = Field(default_factory=ExitCfg)
    llm: LLMCfg = Field(default_factory=LLMCfg)
    schedule: ScheduleCfg = Field(default_factory=ScheduleCfg)


def load_env(path: Path | None = None) -> None:
    """Minimal .env loader (KEY=VALUE lines). Existing env vars win."""
    path = path or ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_limits(path: Path | None = None) -> RiskLimits:
    path = path or ROOT / "config" / "risk.yaml"
    return RiskLimits(**(yaml.safe_load(path.read_text()) or {}))


def load_strategy(path: Path | None = None) -> Strategy:
    path = path or ROOT / "config" / "strategy.yaml"
    return Strategy(**(yaml.safe_load(path.read_text()) or {}))


def data_dir() -> Path:
    d = Path(os.environ.get("RH_AGENT_DATA", ROOT / "data"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def live_allowed(limits: RiskLimits) -> bool:
    """Live trading needs two independent switches: the config file AND an env var."""
    return limits.mode == "live" and os.environ.get("RH_AGENT_ALLOW_LIVE", "").lower() == "yes"
