"""Deterministic signal generation. Pure functions so they can be backtested and unit tested.

The LLM never invents candidates in this design: code proposes, the LLM filters.
"""

from __future__ import annotations

from .config import ExitCfg, SignalCfg
from .models import Candidate


def sma(values: list[float], n: int) -> float | None:
    if n <= 0 or len(values) < n:
        return None
    return sum(values[-n:]) / n


def rsi(closes: list[float], period: int = 14) -> float | None:
    """Wilder's RSI. Returns None if there is not enough data."""
    if len(closes) < period + 1:
        return None
    gains, losses = 0.0, 0.0
    for i in range(1, period + 1):
        change = closes[i] - closes[i - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    avg_gain, avg_loss = gains / period, losses / period
    for i in range(period + 1, len(closes)):
        change = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(change, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-change, 0.0)) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def rsi_mean_reversion(
    symbol: str, closes: list[float], last_price: float, sig: SignalCfg, ex: ExitCfg
) -> Candidate | None:
    """Buy when RSI is oversold but price is still above the long-term trend SMA."""
    if len(closes) < sig.min_bars:
        return None
    series = closes + [last_price]  # include today's live price
    r = rsi(series, sig.rsi_period)
    trend = sma(closes, sig.trend_sma)
    if r is None or trend is None:
        return None
    if r >= sig.entry_rsi_below or last_price <= trend:
        return None
    stop = round(last_price * (1 - ex.stop_pct), 2)
    target = round(last_price * (1 + ex.target_pct), 2)
    return Candidate(
        symbol=symbol,
        ref_price=last_price,
        stop=stop,
        target=target,
        reason=f"RSI({sig.rsi_period})={r:.1f} < {sig.entry_rsi_below} while above SMA{sig.trend_sma} ({trend:.2f})",
        signal_data={"rsi": round(r, 2), "sma": round(trend, 2)},
    )


SIGNALS = {"rsi_mean_reversion": rsi_mean_reversion}


def generate(symbol: str, closes: list[float], last_price: float, sig: SignalCfg, ex: ExitCfg) -> Candidate | None:
    fn = SIGNALS.get(sig.type)
    if fn is None:
        raise ValueError(f"Unknown signal type: {sig.type}")
    return fn(symbol, closes, last_price, sig, ex)
