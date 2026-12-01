"""One cycle of the agent loop. See README for the diagram.

kill switch -> quotes -> sync fills -> account state -> drawdown check -> exits
-> candidates (code) -> LLM review -> sizing -> risk engine -> broker -> journal/alerts
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from . import risk, signals
from .brokers import Broker
from .config import RiskLimits, Strategy
from .journal import Journal
from .llm import Reviewer
from .market import MarketData
from .models import AccountState, Candidate, Decision, Position, Proposal, Quote
from .safety import Alerts, KillSwitch

FilingsFn = Callable[[list[str], int, Path], Awaitable[dict[str, list[dict]]]]


@dataclass
class Deps:
    market: MarketData
    broker: Broker
    reviewer: Reviewer
    journal: Journal
    limits: RiskLimits
    strategy: Strategy
    kill: KillSwitch
    alerts: Alerts
    data_dir: Path
    counterfactual: Broker | None = None  # shadow only: paper-trades what the LLM rejected
    filings_fn: FilingsFn | None = None


@dataclass
class CycleReport:
    status: str
    notes: list[str] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    submitted: list[Proposal] = field(default_factory=list)
    blocked: list[tuple[Proposal, list[str]]] = field(default_factory=list)


async def run_cycle(d: Deps, now: datetime, force: bool = False) -> CycleReport:
    if d.kill.active():
        return CycleReport("halted", [f"kill switch active: {d.kill.reason()}"])
    if not force and not risk.market_open(now, d.limits.trading_window.tz):
        return CycleReport("skipped", ["market closed"])

    mode = d.broker.mode
    cycle_id = d.journal.start_cycle(mode, now)
    rep = CycleReport("ok")
    try:
        await _cycle(d, now, cycle_id, rep)
        d.journal.end_cycle(cycle_id, rep.status, "; ".join(rep.notes))
    except Exception as e:
        rep.status = "error"
        rep.notes.append(f"{type(e).__name__}: {e}")
        d.journal.end_cycle(cycle_id, "error", rep.notes[-1])
        n = d.journal.consecutive_errors()
        d.alerts.send(f"rh-agent cycle error ({n} in a row): {rep.notes[-1]}")
        if n >= d.limits.max_consecutive_errors:
            d.kill.trip(f"{n} consecutive cycle errors; last: {rep.notes[-1]}")
            d.alerts.send("rh-agent KILL SWITCH tripped after repeated errors. Investigate before `rh-agent resume`.")
    for ev in rep.events:
        d.alerts.send(ev)
    return rep


async def _cycle(d: Deps, now: datetime, cycle_id: int, rep: CycleReport) -> None:
    universe = [s.upper() for s in d.strategy.universe]
    held = set(d.journal.positions(d.broker.mode))
    if d.counterfactual:
        held |= set(d.journal.positions(d.counterfactual.mode))
    quotes = await d.market.get_quotes(sorted(set(universe) | held))

    rep.events += await d.broker.sync(quotes, now)
    if d.counterfactual:
        rep.events += await d.counterfactual.sync(quotes, now)

    state = await d.broker.account_state(quotes, now)
    d.journal.record_equity(d.broker.mode, state.equity, now)

    if risk.drawdown_breached(state.equity, state.high_water_mark, d.limits):
        msg = (f"drawdown limit hit: equity {state.equity:.2f} vs high-water mark "
               f"{state.high_water_mark:.2f} (max {d.limits.max_drawdown_pct:.0%})")
        d.kill.trip(msg)
        d.alerts.send(f"rh-agent KILL SWITCH: {msg}")
        rep.status = "halted"
        rep.notes.append(msg)
        return

    # ---- exits first ------------------------------------------------------------------
    await _manage_exits(d, d.broker, state, quotes, now, cycle_id, rep)
    cf_state = None
    if d.counterfactual:
        cf_state = await d.counterfactual.account_state(quotes, now)
        d.journal.record_equity(d.counterfactual.mode, cf_state.equity, now)
        await _manage_exits(d, d.counterfactual, cf_state, quotes, now, cycle_id, rep, quiet=True)

    # ---- entries --------------------------------------------------------------------------
    day_pnl = state.realized_pnl_today + state.unrealized_pnl
    if state.orders_today >= d.limits.max_orders_per_day:
        rep.notes.append("max orders for today reached; no new entries")
    elif day_pnl <= -abs(d.limits.max_daily_loss_usd):
        rep.notes.append(f"daily loss limit hit ({day_pnl:.2f}); no new entries")
    elif not risk.in_window(now, d.limits):
        rep.notes.append("outside entry window; exits only")
    else:
        await _entries(d, state, cf_state, quotes, universe, now, cycle_id, rep)

    rep.events += await d.broker.sync(quotes, now)
    if d.counterfactual:
        await d.counterfactual.sync(quotes, now)


async def _manage_exits(d: Deps, broker: Broker, state: AccountState, quotes: dict[str, Quote], now: datetime,
                        cycle_id: int, rep: CycleReport, quiet: bool = False) -> None:
    pending_sells = {o["symbol"] for o in d.journal.open_orders(broker.mode) if o["side"] == "sell"}
    for sym, pos in state.positions.items():
        q = quotes.get(sym)
        if q is None or sym in pending_sells:
            continue
        reason = _exit_reason(pos, q, now, d.strategy.exit.max_hold_days)
        if not reason:
            continue
        p = Proposal(symbol=sym, side="sell", quantity=pos.quantity, limit_price=_cents_down(q.bid),
                     intent="exit", exit_reason=reason, thesis=f"exit: {reason}")
        v = risk.check_exit(p, state, q, d.limits)
        d.journal.log_verdict(cycle_id, broker.mode, p, v, now)
        if v.approved:
            await broker.submit(p, cycle_id, now)
            if not quiet:
                rep.submitted.append(p)
        elif not quiet:
            rep.blocked.append((p, v.reasons))
            d.alerts.send(f"EXIT BLOCKED for {sym} ({reason}): {'; '.join(v.reasons)}. Check the account manually.")


def _cents_up(x: float) -> float:
    return math.ceil(round(x * 100, 6)) / 100


def _cents_down(x: float) -> float:
    return math.floor(round(x * 100, 6)) / 100


def _exit_reason(pos: Position, q: Quote, now: datetime, max_hold_days: int) -> str | None:
    if pos.stop is not None and q.bid <= pos.stop:
        return "stop"
    if pos.target is not None and q.bid >= pos.target:
        return "target"
    if pos.opened_at is not None and (now - pos.opened_at).days >= max_hold_days:
        return "time"
    return None


async def _entries(d: Deps, state: AccountState, cf_state: AccountState | None, quotes: dict[str, Quote],
                   universe: list[str], now: datetime, cycle_id: int, rep: CycleReport) -> None:
    pending_buys = {o["symbol"] for o in d.journal.open_orders(d.broker.mode) if o["side"] == "buy"}
    cands: list[Candidate] = []
    for sym in universe:
        q = quotes.get(sym)
        if q is None or sym in state.positions or sym in pending_buys:
            continue
        closes = await d.market.get_daily_closes(sym)
        c = signals.generate(sym, closes, q.last, d.strategy.signal, d.strategy.exit)
        if c:
            cands.append(c)
            d.journal.log_candidate(cycle_id, c)
    rep.candidates = cands
    if not cands:
        rep.notes.append("no candidates")
        return

    today = now.date()
    earnings = {c.symbol: (await d.market.get_earnings(c.symbol, today)).next_report for c in cands}

    # Reuse today's decision for a symbol instead of asking the reviewer again every cycle.
    # Without this, a rejected candidate is re-sent to the LLM every 15 minutes all day.
    day_key = now.astimezone(timezone.utc).date().isoformat()
    cached = {c.symbol: dec for c in cands if (dec := d.journal.decision_on(c.symbol, day_key))}
    fresh = [c for c in cands if c.symbol not in cached]

    filings: dict[str, list[dict]] = {}
    if fresh and d.strategy.llm.enabled and d.filings_fn:
        filings = await d.filings_fn([c.symbol for c in fresh], d.strategy.llm.filings_lookback_days, d.data_dir)
    context = {
        "as_of": now.isoformat(),
        "next_earnings": {k: (v.isoformat() if v else None) for k, v in earnings.items()},
        "recent_sec_filings": filings,
        "open_positions": [p.model_dump(mode="json") for p in state.positions.values()],
        "account": {"equity": state.equity, "day_pnl": state.realized_pnl_today + state.unrealized_pnl},
    }
    decisions = await d.reviewer.review(fresh, context) if fresh else []
    for x in decisions:
        d.journal.log_decision(cycle_id, x)
    rep.decisions = decisions
    by_sym = {**cached, **{x.symbol: x for x in decisions}}

    for c in cands:
        dec = by_sym.get(c.symbol)
        q = quotes[c.symbol]
        approved_by_llm = dec is not None and dec.action == "approve"
        if approved_by_llm:
            await _try_entry(d, d.broker, state, c, q, dec.size_factor, earnings.get(c.symbol), universe, now,
                             cycle_id, rep, record=True)
        elif d.counterfactual and cf_state is not None:
            await _try_entry(d, d.counterfactual, cf_state, c, q, 1.0, earnings.get(c.symbol), universe, now,
                             cycle_id, rep, record=False)


async def _try_entry(d: Deps, broker: Broker, state: AccountState, c: Candidate, q: Quote, size_factor: float,
                     next_earnings, universe: list[str], now: datetime, cycle_id: int, rep: CycleReport,
                     record: bool) -> None:
    limit = _cents_up(q.ask)
    qty = risk.position_size(state.equity, limit, c.stop, d.limits, size_factor)
    if qty <= 0:
        if record:
            rep.notes.append(f"{c.symbol}: position size rounds to 0 shares at this account size")
        return
    p = Proposal(symbol=c.symbol, side="buy", quantity=qty, limit_price=limit, stop_price=c.stop,
                 target_price=c.target, intent="entry", thesis=c.reason)
    v = risk.check_entry(p, state, q, d.limits, now, next_earnings, universe)
    d.journal.log_verdict(cycle_id, broker.mode, p, v, now)
    if not v.approved:
        if record:
            rep.blocked.append((p, v.reasons))
        return
    res = await broker.submit(p, cycle_id, now)
    if not res.accepted:
        if record:
            rep.blocked.append((p, res.warnings or [res.status]))
            d.alerts.send(f"Order for {p.symbol} not placed: {'; '.join(res.warnings) or res.status}")
        return
    # Reserve capacity so later candidates in this same cycle respect the limits.
    state.orders_today += 1
    state.buying_power -= qty * limit
    state.positions[c.symbol] = Position(symbol=c.symbol, quantity=qty, avg_cost=limit, stop=c.stop,
                                         target=c.target, opened_at=now)
    if record:
        rep.submitted.append(p)
