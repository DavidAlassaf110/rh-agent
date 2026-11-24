"""The risk engine: deterministic checks every order must pass.

Rules of this module:
- Pure functions only. No network, no LLM, no clock reads (time is passed in).
- Fail closed: anything missing or odd is a rejection.
- Exits get a lighter rulebook than entries, because blocking an exit can be worse
  than letting it through (you always want to be able to get out).
"""

from __future__ import annotations

import math
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from .config import RiskLimits
from .models import AccountState, Proposal, Quote, Verdict


def position_size(equity: float, entry: float, stop: float, limits: RiskLimits, size_factor: float = 1.0) -> float:
    """Shares such that hitting the stop loses at most risk_per_trade_pct of equity, and the
    position is no larger than max_position_pct of equity. Whole shares unless
    fractional_shares is on (then rounded down to 0.0001). Small accounts trading high-priced
    stocks often size to 0 whole shares; the trade is then skipped, which is intended."""
    if equity <= 0 or entry <= 0 or stop <= 0 or stop >= entry:
        return 0
    size_factor = min(max(size_factor, 0.0), 1.0)
    by_risk = (equity * limits.risk_per_trade_pct) / (entry - stop)
    by_notional = (equity * limits.max_position_pct) / entry
    raw = min(by_risk, by_notional) * size_factor
    if limits.fractional_shares:
        return max(math.floor(raw * 10_000) / 10_000, 0.0)
    return float(max(int(math.floor(raw)), 0))


def in_window(now: datetime, limits: RiskLimits) -> bool:
    tz = ZoneInfo(limits.trading_window.tz)
    local = now.astimezone(tz)
    if local.weekday() >= 5:
        return False
    start = time.fromisoformat(limits.trading_window.start)
    end = time.fromisoformat(limits.trading_window.end)
    return start <= local.time() <= end


def market_open(now: datetime, tz: str = "America/New_York") -> bool:
    """Regular session check. Does not know about exchange holidays."""
    local = now.astimezone(ZoneInfo(tz))
    return local.weekday() < 5 and time(9, 30) <= local.time() <= time(16, 0)


def _sanity(p: Proposal, quote: Quote | None, limits: RiskLimits, reasons: list[str]) -> None:
    if p.order_type != "limit":
        reasons.append(f"order type {p.order_type!r} not allowed; limit orders only")
    if not (isinstance(p.quantity, (int, float)) and math.isfinite(p.quantity) and p.quantity > 0):
        reasons.append(f"invalid quantity {p.quantity}")
    if not (math.isfinite(p.limit_price) and p.limit_price > 0):
        reasons.append(f"invalid limit price {p.limit_price}")
    if quote is None or quote.bid <= 0 or quote.ask <= 0 or quote.ask < quote.bid:
        reasons.append("no valid quote")
        return
    deviation = abs(p.limit_price - quote.mid) / quote.mid
    if deviation > limits.max_limit_deviation_pct:
        reasons.append(
            f"limit {p.limit_price:.2f} is {deviation:.2%} from mid {quote.mid:.2f} "
            f"(max {limits.max_limit_deviation_pct:.2%})"
        )


def check_entry(
    p: Proposal,
    state: AccountState,
    quote: Quote | None,
    limits: RiskLimits,
    now: datetime,
    next_earnings: date | None,
    universe: list[str],
) -> Verdict:
    reasons: list[str] = []
    sym = p.symbol.upper()

    if p.side != "buy" or p.intent != "entry":
        reasons.append("entries must be buys (no short selling)")
    if not in_window(now, limits):
        reasons.append("outside the entry trading window")

    allowed = [s.upper() for s in (limits.allowed_symbols or universe)]
    if sym not in allowed:
        reasons.append(f"{sym} not in the allowed universe")
    if sym in {s.upper() for s in limits.blocked_symbols}:
        reasons.append(f"{sym} is blocked")
    if sym in state.positions:
        reasons.append(f"already holding {sym}")
    if len(state.positions) >= limits.max_positions:
        reasons.append(f"max positions reached ({limits.max_positions})")
    if state.orders_today >= limits.max_orders_per_day:
        reasons.append(f"max orders per day reached ({limits.max_orders_per_day})")

    day_pnl = state.realized_pnl_today + state.unrealized_pnl
    if day_pnl <= -abs(limits.max_daily_loss_usd):
        reasons.append(f"daily loss limit hit ({day_pnl:.2f})")

    _sanity(p, quote, limits, reasons)
    if quote is not None and quote.bid > 0 and quote.ask > 0:
        if quote.last < limits.min_price:
            reasons.append(f"price {quote.last:.2f} below minimum {limits.min_price:.2f}")
        if quote.spread_pct > limits.max_spread_pct:
            reasons.append(f"spread {quote.spread_pct:.2%} above max {limits.max_spread_pct:.2%}")

    notional = p.quantity * p.limit_price
    if notional > state.equity * limits.max_position_pct + 1e-9:
        reasons.append(f"position ${notional:.2f} exceeds {limits.max_position_pct:.0%} of equity")
    if notional > state.buying_power + 1e-9:
        reasons.append(f"position ${notional:.2f} exceeds buying power ${state.buying_power:.2f}")

    if limits.require_stop:
        if p.stop_price is None:
            reasons.append("no stop price")
        elif p.stop_price >= p.limit_price:
            reasons.append("stop must be below entry")
        else:
            stop_dist = (p.limit_price - p.stop_price) / p.limit_price
            if stop_dist > limits.max_stop_distance_pct:
                reasons.append(f"stop distance {stop_dist:.2%} exceeds {limits.max_stop_distance_pct:.2%}")
            loss_at_stop = p.quantity * (p.limit_price - p.stop_price)
            if loss_at_stop > state.equity * limits.risk_per_trade_pct + 0.01:
                reasons.append(f"loss at stop ${loss_at_stop:.2f} exceeds per-trade risk budget")
            if p.target_price is not None:
                rr = (p.target_price - p.limit_price) / (p.limit_price - p.stop_price)
                if rr < limits.min_reward_risk:
                    reasons.append(f"reward/risk {rr:.2f} below {limits.min_reward_risk}")
            else:
                reasons.append("no target price")

    if next_earnings is not None:
        days = (next_earnings - now.date()).days
        if 0 <= days <= limits.earnings_blackout_days:
            reasons.append(f"earnings in {days} day(s) ({next_earnings})")

    return Verdict(approved=not reasons, reasons=reasons)


def check_exit(p: Proposal, state: AccountState, quote: Quote | None, limits: RiskLimits) -> Verdict:
    """Exits only need to be sells that reduce a real position at a sane price."""
    reasons: list[str] = []
    sym = p.symbol.upper()
    if p.side != "sell" or p.intent != "exit":
        reasons.append("exits must be sells")
    held = state.positions.get(sym)
    if held is None:
        reasons.append(f"no position in {sym} to sell")
    elif p.quantity > held.quantity + 1e-9:
        reasons.append(f"sell quantity {p.quantity} exceeds held {held.quantity} (no shorting)")
    # Wider price tolerance for exits: a stop-out in a fast market must still go through.
    exit_limits = limits.model_copy(update={"max_limit_deviation_pct": max(limits.max_limit_deviation_pct, 0.03)})
    _sanity(p, quote, exit_limits, reasons)
    return Verdict(approved=not reasons, reasons=reasons)


def drawdown_breached(equity: float, high_water_mark: float | None, limits: RiskLimits) -> bool:
    if not high_water_mark or high_water_mark <= 0:
        return False
    return (high_water_mark - equity) / high_water_mark >= limits.max_drawdown_pct
