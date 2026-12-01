"""Load risk limits, strategy settings and environment variables."""

from __future__ import annotations

import os
import sys
from datetime import time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

ROOT = Path(os.environ.get("RH_AGENT_HOME", Path.cwd()))

Fraction = Field(gt=0, le=1)  # a share of something, written as a decimal (0.05 = 5%)


class ConfigError(ValueError):
    """A config file is missing a setting, has a typo, or has an impossible value."""


class _Strict(BaseModel):
    # A typo like `max_positons` must be an error, not silently ignored: in a risk file,
    # an ignored setting means a limit you think is on is actually off.
    model_config = ConfigDict(extra="forbid")


class TradingWindow(_Strict):
    start: str = "09:45"
    end: str = "15:45"
    tz: str = "America/New_York"

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        try:
            time.fromisoformat(v)
        except ValueError:
            raise ValueError(f"{v!r} is not a time like 09:45") from None
        return v

    @field_validator("tz")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"{v!r} is not a time zone name like America/New_York") from None
        return v

    @model_validator(mode="after")
    def _order(self) -> "TradingWindow":
        if time.fromisoformat(self.start) >= time.fromisoformat(self.end):
            raise ValueError("start must be before end")
        return self


class RiskLimits(_Strict):
    mode: Literal["shadow", "live"] = "shadow"
    paper_equity: float = Field(default=1000.0, gt=0)
    risk_per_trade_pct: float = Field(default=0.01, gt=0, le=0.10)
    max_position_pct: float = Field(default=0.20, gt=0, le=1)
    max_positions: int = Field(default=5, ge=1)
    fractional_shares: bool = False
    max_orders_per_day: int = Field(default=6, ge=1)
    max_daily_loss_usd: float = Field(default=30.0, gt=0)
    max_drawdown_pct: float = Field(default=0.15, gt=0, le=1)
    min_price: float = Field(default=5.0, ge=0)
    max_spread_pct: float = Field(default=0.005, gt=0, le=1)
    max_limit_deviation_pct: float = Field(default=0.01, gt=0, le=1)
    stale_order_minutes: int = Field(default=10, ge=1)
    require_stop: bool = True
    max_stop_distance_pct: float = Field(default=0.08, gt=0, le=1)
    min_reward_risk: float = Field(default=1.5, ge=0)
    earnings_blackout_days: int = Field(default=3, ge=0)
    allowed_symbols: list[str] = Field(default_factory=list)
    blocked_symbols: list[str] = Field(default_factory=list)
    trading_window: TradingWindow = Field(default_factory=TradingWindow)
    max_consecutive_errors: int = Field(default=3, ge=1)


class SignalCfg(_Strict):
    type: Literal["rsi_mean_reversion"] = "rsi_mean_reversion"
    rsi_period: int = Field(default=14, ge=2)
    entry_rsi_below: float = Field(default=32, gt=0, lt=100)
    trend_sma: int = Field(default=200, ge=2)
    min_bars: int = Field(default=210, ge=2)

    @model_validator(mode="after")
    def _enough_history(self) -> "SignalCfg":
        if self.min_bars < max(self.trend_sma, self.rsi_period + 1):
            raise ValueError(f"min_bars ({self.min_bars}) must be at least trend_sma ({self.trend_sma}) "
                             f"and rsi_period + 1 ({self.rsi_period + 1})")
        return self


class ExitCfg(_Strict):
    stop_pct: float = Field(default=0.05, gt=0, lt=1)
    target_pct: float = Field(default=0.08, gt=0)
    max_hold_days: int = Field(default=10, ge=1)


class LLMCfg(_Strict):
    enabled: bool = True
    model: str = "claude-sonnet-5-5"
    max_tokens: int = Field(default=2000, ge=100)
    filings_lookback_days: int = Field(default=14, ge=0)


class ScheduleCfg(_Strict):
    interval_minutes: int = Field(default=15, ge=1)


class Strategy(_Strict):
    name: str = "rsi-dip-uptrend-v0"
    universe: list[str] = Field(default_factory=lambda: ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META"],
                                min_length=1)
    signal: SignalCfg = Field(default_factory=SignalCfg)
    exit: ExitCfg = Field(default_factory=ExitCfg)
    llm: LLMCfg = Field(default_factory=LLMCfg)
    schedule: ScheduleCfg = Field(default_factory=ScheduleCfg)

    @field_validator("universe")
    @classmethod
    def _upper(cls, v: list[str]) -> list[str]:
        return [s.strip().upper() for s in v if s.strip()]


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


def _load(path: Path, model: type[_Strict]):
    """Read a YAML config. A missing file means 'use the defaults' (with a note on stderr);
    anything malformed raises ConfigError with the file name and the problem in plain words."""
    if not path.exists():
        print(f"note: {path} not found, using built-in defaults", file=sys.stderr)
        return model()
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark else ""
        raise ConfigError(f"{path.name}{where}: not valid YAML") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name}: expected 'setting: value' lines at the top level")
    try:
        return model(**data)
    except ValidationError as e:
        problems = []
        for err in e.errors():
            where = ".".join(str(x) for x in err["loc"]) or "(file)"
            msg = "unknown setting (typo?)" if err["type"] == "extra_forbidden" else err["msg"]
            problems.append(f"  {where}: {msg.removeprefix('Value error, ')}")
        raise ConfigError(f"{path.name} has {len(problems)} problem(s):\n" + "\n".join(problems)) from None


def load_limits(path: Path | None = None) -> RiskLimits:
    return _load(path or ROOT / "config" / "risk.yaml", RiskLimits)


def load_strategy(path: Path | None = None) -> Strategy:
    return _load(path or ROOT / "config" / "strategy.yaml", Strategy)


def data_dir() -> Path:
    d = Path(os.environ.get("RH_AGENT_DATA", ROOT / "data"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def live_allowed(limits: RiskLimits) -> bool:
    """Live trading needs two independent switches: the config file AND an env var."""
    return limits.mode == "live" and os.environ.get("RH_AGENT_ALLOW_LIVE", "").lower() == "yes"
