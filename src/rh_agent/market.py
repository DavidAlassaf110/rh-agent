"""Maps Robinhood MCP tool calls to the agent's data types.

PHASE 0 TODO (see GAMEPLAN.md): Robinhood publishes tool names but not full argument or
response schemas. The argument names in TOOL_ARGS and the field names in the parsers are
best guesses. Before trusting anything:

    rh-agent tools --dump tool_schemas.json   # exact input schemas from the live server
    rh-agent probe AAPL                       # raw responses for every read tool used here

then fix TOOL_ARGS and the `_parse_*` functions below. Everything Robinhood-specific lives
in this one file so that is the only place you need to edit.
"""

from __future__ import annotations

import os
from datetime import date, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from .models import AccountState, EarningsInfo, Position, Proposal, Quote
from .robinhood import RobinhoodMCP

def _acct() -> dict:
    # RH_AGENTIC_ACCOUNT is set in .env after running `rh-agent accounts`. Reads on this
    # server span all your accounts, so scope account-level reads to the agentic account.
    acct = os.environ.get("RH_AGENTIC_ACCOUNT", "")
    return {"account_number": acct} if acct else {}


# One place to fix argument names once you've seen `rh-agent tools --dump`.
TOOL_ARGS = {
    "get_equity_quotes": lambda symbols: {"symbols": symbols},
    "get_equity_historicals": lambda symbol: {"symbols": [symbol], "interval": "day", "span": "year"},
    "get_earnings_results": lambda symbol: {"symbol": symbol},
    "get_portfolio": lambda: _acct(),
    "get_equity_positions": lambda: _acct(),
    "get_equity_orders": lambda: _acct(),
    "review_equity_order": lambda p: _order_args(p),
    "place_equity_order": lambda p: _order_args(p),
    "cancel_equity_order": lambda order_id: {"order_id": order_id},
}


def _order_args(p: Proposal) -> dict:
    # Parameter names from the server's published tool record: side, symbol, order_type,
    # quantity, limit_price, time_in_force. Confirm allowed values with `rh-agent tools`.
    return {
        "side": p.side,
        "symbol": p.symbol,
        "order_type": "limit",
        "quantity": p.quantity,
        "limit_price": round(p.limit_price, 2),
        "time_in_force": "gfd",
    }


class MarketData(Protocol):
    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]: ...
    async def get_daily_closes(self, symbol: str) -> list[float]: ...
    async def get_earnings(self, symbol: str, today: date) -> EarningsInfo: ...


class Execution(Protocol):
    async def get_account(self) -> tuple[float, float, dict[str, Position]]: ...
    async def review_order(self, p: Proposal) -> list[str]: ...
    async def place_order(self, p: Proposal) -> tuple[str | None, dict]: ...
    async def cancel_order(self, order_id: str) -> None: ...
    async def order_status(self, order_id: str) -> tuple[str, float | None]: ...


# ---- tolerant parsing helpers ------------------------------------------------------------

def _items(resp: Any) -> list[dict]:
    if isinstance(resp, list):
        return [r for r in resp if isinstance(r, dict)]
    if isinstance(resp, dict):
        for key in ("results", "data", "items", "quotes", "positions", "orders", "accounts"):
            if isinstance(resp.get(key), list):
                return [r for r in resp[key] if isinstance(r, dict)]
        return [resp]
    return []


def _num(d: dict, *keys: str) -> float | None:
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def _parse_quotes(resp: Any) -> dict[str, Quote]:
    out: dict[str, Quote] = {}
    for q in _items(resp):
        sym = (q.get("symbol") or "").upper()
        bid = _num(q, "bid_price", "bid")
        ask = _num(q, "ask_price", "ask")
        last = _num(q, "last_trade_price", "last_extended_hours_trade_price", "last", "price")
        if sym and bid and ask and last:
            out[sym] = Quote(symbol=sym, bid=bid, ask=ask, last=last)
    return out


def _parse_bars(resp: Any) -> list[tuple[str, float]]:
    """(bar date 'YYYY-MM-DD', close) sorted oldest first."""
    bars: list[dict] = []
    for item in _items(resp):
        if isinstance(item.get("historicals"), list):
            bars.extend(item["historicals"])
        elif "close_price" in item or "close" in item:
            bars.append(item)
    out = [(str(b.get("begins_at") or b.get("date") or "")[:10], c)
           for b in bars if (c := _num(b, "close_price", "close")) is not None]
    return sorted(out, key=lambda x: x[0])


def _parse_closes(resp: Any) -> list[float]:
    return [c for _, c in _parse_bars(resp)]


def _parse_earnings(resp: Any, today: date) -> date | None:
    upcoming: list[date] = []
    for item in _items(resp):
        candidates = [item.get("date"), item.get("report_date")]
        if isinstance(item.get("report"), dict):
            candidates.append(item["report"].get("date"))
        for c in candidates:
            try:
                d = date.fromisoformat(str(c)[:10])
            except ValueError:
                continue
            if d >= today:
                upcoming.append(d)
    return min(upcoming) if upcoming else None


def _parse_warnings(resp: Any) -> list[str]:
    warnings: list[str] = []
    if isinstance(resp, dict):
        for key in ("warnings", "alerts", "errors", "messages"):
            val = resp.get(key)
            if isinstance(val, list):
                warnings += [w if isinstance(w, str) else (w.get("message") or str(w)) for w in val]
            elif isinstance(val, str) and val:
                warnings.append(val)
    return warnings


# ---- the adapter -----------------------------------------------------------------------

class RobinhoodMarket:
    def __init__(self, rh: RobinhoodMCP):
        self.rh = rh
        self._closes_cache: dict[tuple[str, str], list[float]] = {}

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        out: dict[str, Quote] = {}
        for i in range(0, len(symbols), 20):  # tool accepts up to 20 symbols
            out.update(_parse_quotes(await self.rh.call("get_equity_quotes", TOOL_ARGS["get_equity_quotes"](symbols[i:i + 20]))))
        return out

    async def get_daily_closes(self, symbol: str) -> list[float]:
        """Completed daily closes, oldest first. Today's in-progress bar is dropped (the live
        price is appended by the signal), and results are cached for the trading day."""
        today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        key = (symbol, today)
        if key not in self._closes_cache:
            resp = await self.rh.call("get_equity_historicals", TOOL_ARGS["get_equity_historicals"](symbol))
            self._closes_cache[key] = [c for d, c in _parse_bars(resp) if d != today]
        return self._closes_cache[key]

    async def get_earnings(self, symbol: str, today: date) -> EarningsInfo:
        resp = await self.rh.call("get_earnings_results", TOOL_ARGS["get_earnings_results"](symbol))
        return EarningsInfo(symbol=symbol, next_report=_parse_earnings(resp, today))

    async def get_account(self) -> tuple[float, float, dict[str, Position]]:
        port = await self.rh.call("get_portfolio", TOOL_ARGS["get_portfolio"]())
        p = _items(port)[0] if _items(port) else {}
        equity = _num(p, "total_value", "equity", "portfolio_value", "market_value") or 0.0
        buying_power = _num(p, "buying_power", "cash", "withdrawable_amount") or 0.0
        positions: dict[str, Position] = {}
        for pos in _items(await self.rh.call("get_equity_positions", TOOL_ARGS["get_equity_positions"]())):
            sym = (pos.get("symbol") or "").upper()
            qty = _num(pos, "quantity", "shares") or 0.0
            cost = _num(pos, "average_buy_price", "average_cost", "cost_basis_per_share") or 0.0
            if sym and qty > 0:
                positions[sym] = Position(symbol=sym, quantity=qty, avg_cost=cost)
        return equity, buying_power, positions

    async def review_order(self, p: Proposal) -> list[str]:
        return _parse_warnings(await self.rh.call("review_equity_order", TOOL_ARGS["review_equity_order"](p)))

    async def place_order(self, p: Proposal) -> tuple[str | None, dict]:
        resp = await self.rh.call("place_equity_order", TOOL_ARGS["place_equity_order"](p), allow_write=True)
        item = _items(resp)[0] if _items(resp) else {}
        return (item.get("id") or item.get("order_id")), (resp if isinstance(resp, dict) else {"resp": resp})

    async def cancel_order(self, order_id: str) -> None:
        await self.rh.call("cancel_equity_order", TOOL_ARGS["cancel_equity_order"](order_id), allow_write=True)

    async def order_status(self, order_id: str) -> tuple[str, float | None]:
        for o in _items(await self.rh.call("get_equity_orders", TOOL_ARGS["get_equity_orders"]())):
            if (o.get("id") or o.get("order_id")) == order_id:
                state = str(o.get("state") or o.get("status") or "").lower()
                price = _num(o, "average_price", "executed_price", "price")
                return state, price
        return "unknown", None
