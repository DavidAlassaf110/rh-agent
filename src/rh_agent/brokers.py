"""Brokers turn approved proposals into orders.

ShadowBroker: paper trades against live quotes and records everything in the journal.
LiveBroker:   review_equity_order -> place_equity_order on the Robinhood agentic account.

Both expose the same interface so the orchestrator never knows which one it is using.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol

from .config import RiskLimits
from .journal import Journal
from .market import Execution
from .models import AccountState, OrderResult, Position, Proposal, Quote


class Broker(Protocol):
    mode: str

    async def submit(self, p: Proposal, cycle_id: int, now: datetime) -> OrderResult: ...
    async def sync(self, quotes: dict[str, Quote], now: datetime) -> list[str]: ...
    async def account_state(self, quotes: dict[str, Quote], now: datetime) -> AccountState: ...


def _day(now: datetime) -> str:
    return now.astimezone(timezone.utc).date().isoformat()


def _apply_fill(journal: Journal, mode: str, order, price: float, now: datetime) -> str:
    """Update positions/trades after a fill. Shared by shadow and live."""
    sym = order["symbol"]
    positions = journal.positions(mode)
    if order["side"] == "buy":
        prev = positions.get(sym)
        qty = order["quantity"] + (prev.quantity if prev else 0)
        avg = ((prev.quantity * prev.avg_cost) if prev else 0) + order["quantity"] * price
        journal.upsert_position(mode, Position(
            symbol=sym, quantity=qty, avg_cost=round(avg / qty, 4),
            stop=order["stop_price"], target=order["target_price"],
            opened_at=prev.opened_at if prev else now,
        ))
        return f"[{mode}] BOUGHT {order['quantity']:g} {sym} @ {price:.2f}"
    held = positions.get(sym)
    if held is None:
        return f"[{mode}] sell fill for {sym} with no tracked position"
    pnl = journal.record_trade(mode, sym, order["quantity"], held.avg_cost, price, held.opened_at, now,
                               order["exit_reason"] or "exit")
    remaining = held.quantity - order["quantity"]
    if remaining <= 1e-9:
        journal.remove_position(mode, sym)
    else:
        journal.upsert_position(mode, held.model_copy(update={"quantity": remaining}))
    return f"[{mode}] SOLD {order['quantity']:g} {sym} @ {price:.2f} ({order['exit_reason']}) P&L {pnl:+.2f}"


class ShadowBroker:
    """Paper trading with conservative fills: buys fill at the ask, sells at the bid,
    and only when the quote crosses the limit."""

    def __init__(self, journal: Journal, limits: RiskLimits, mode: str = "shadow"):
        self.journal = journal
        self.limits = limits
        self.mode = mode

    async def submit(self, p: Proposal, cycle_id: int, now: datetime) -> OrderResult:
        oid = self.journal.record_order(cycle_id, self.mode, p, "pending", now)
        return OrderResult(accepted=True, order_id=str(oid), status="pending")

    async def sync(self, quotes: dict[str, Quote], now: datetime) -> list[str]:
        events: list[str] = []
        for o in self.journal.open_orders(self.mode):
            q = quotes.get(o["symbol"])
            age = now - datetime.fromisoformat(o["ts"])
            if q is not None:
                if o["side"] == "buy" and q.ask <= o["limit_price"]:
                    self.journal.set_order_status(o["id"], "filled", q.ask, now)
                    events.append(_apply_fill(self.journal, self.mode, o, q.ask, now))
                    continue
                if o["side"] == "sell" and q.bid >= o["limit_price"]:
                    self.journal.set_order_status(o["id"], "filled", q.bid, now)
                    events.append(_apply_fill(self.journal, self.mode, o, q.bid, now))
                    continue
            if age > timedelta(minutes=self.limits.stale_order_minutes):
                # Stale entries are dropped; stale exits are cancelled so the next cycle re-prices them.
                self.journal.set_order_status(o["id"], "cancelled")
                events.append(f"[{self.mode}] cancelled stale {o['intent']} order for {o['symbol']}")
        return events

    async def account_state(self, quotes: dict[str, Quote], now: datetime) -> AccountState:
        positions = self.journal.positions(self.mode)
        realized_all = self.journal.realized_pnl(self.mode)
        unrealized = 0.0
        cost = 0.0
        for sym, pos in positions.items():
            mark = quotes[sym].bid if sym in quotes else pos.avg_cost
            unrealized += (mark - pos.avg_cost) * pos.quantity
            cost += pos.avg_cost * pos.quantity
        pending_buys = sum(o["quantity"] * o["limit_price"] for o in self.journal.open_orders(self.mode)
                           if o["side"] == "buy")
        cash = self.limits.paper_equity + realized_all - cost
        return AccountState(
            equity=round(cash + cost + unrealized, 2),
            buying_power=round(cash - pending_buys, 2),
            positions=positions,
            realized_pnl_today=self.journal.realized_pnl(self.mode, _day(now)),
            unrealized_pnl=round(unrealized, 2),
            orders_today=self.journal.orders_today(self.mode, now),
            high_water_mark=self.journal.high_water_mark(self.mode),
        )


class LiveBroker:
    """Real orders on the Robinhood agentic account. Only constructed when live_allowed()."""

    mode = "live"

    def __init__(self, journal: Journal, limits: RiskLimits, execution: Execution, default_stop_pct: float):
        self.journal = journal
        self.limits = limits
        self.ex = execution
        self.default_stop_pct = default_stop_pct

    async def submit(self, p: Proposal, cycle_id: int, now: datetime) -> OrderResult:
        warnings = await self.ex.review_order(p)
        if warnings:
            self.journal.record_order(cycle_id, self.mode, p, "blocked", now)
            return OrderResult(accepted=False, status="blocked", warnings=warnings)
        order_id, raw = await self.ex.place_order(p)
        self.journal.record_order(cycle_id, self.mode, p, "submitted", now, broker_order_id=order_id)
        return OrderResult(accepted=order_id is not None, order_id=order_id, status="submitted", raw=raw)

    async def sync(self, quotes: dict[str, Quote], now: datetime) -> list[str]:
        events: list[str] = []
        for o in self.journal.open_orders(self.mode):
            if not o["broker_order_id"]:
                continue
            state, price = await self.ex.order_status(o["broker_order_id"])
            if state == "filled" and price:
                self.journal.set_order_status(o["id"], "filled", price, now)
                events.append(_apply_fill(self.journal, self.mode, o, price, now))
            elif state in {"cancelled", "canceled", "rejected", "failed"}:
                self.journal.set_order_status(o["id"], state)
                events.append(f"[live] order for {o['symbol']} {state}")
            elif now - datetime.fromisoformat(o["ts"]) > timedelta(minutes=self.limits.stale_order_minutes):
                try:
                    await self.ex.cancel_order(o["broker_order_id"])
                except Exception as e:  # may have filled in the meantime; re-check next cycle
                    events.append(f"[live] cancel failed for {o['symbol']} ({e}); will re-check")
                    continue
                self.journal.set_order_status(o["id"], "cancelled")
                events.append(f"[live] cancelled stale {o['intent']} order for {o['symbol']}")
        return events

    async def account_state(self, quotes: dict[str, Quote], now: datetime) -> AccountState:
        equity, buying_power, broker_positions = await self.ex.get_account()
        tracked = self.journal.positions(self.mode)
        positions: dict[str, Position] = {}
        unrealized = 0.0
        for sym, bp in broker_positions.items():
            meta = tracked.get(sym)
            stop = meta.stop if meta and meta.stop else round(bp.avg_cost * (1 - self.default_stop_pct), 2)
            positions[sym] = bp.model_copy(update={
                "stop": stop, "target": meta.target if meta else None,
                "opened_at": meta.opened_at if meta else None,
            })
            if sym in quotes:
                unrealized += (quotes[sym].bid - bp.avg_cost) * bp.quantity
        return AccountState(
            equity=equity, buying_power=buying_power, positions=positions,
            realized_pnl_today=self.journal.realized_pnl(self.mode, _day(now)),
            unrealized_pnl=round(unrealized, 2),
            orders_today=self.journal.orders_today(self.mode, now),
            high_water_mark=self.journal.high_water_mark(self.mode),
        )
