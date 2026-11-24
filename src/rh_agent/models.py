"""Plain data types shared across the agent. No I/O here."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

Side = Literal["buy", "sell"]


class Quote(BaseModel):
    symbol: str
    bid: float
    ask: float
    last: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_pct(self) -> float:
        return (self.ask - self.bid) / self.mid if self.mid > 0 else float("inf")


class Position(BaseModel):
    symbol: str
    quantity: float
    avg_cost: float
    stop: float | None = None
    target: float | None = None
    opened_at: datetime | None = None


class AccountState(BaseModel):
    equity: float
    buying_power: float
    positions: dict[str, Position] = Field(default_factory=dict)
    realized_pnl_today: float = 0.0
    unrealized_pnl: float = 0.0
    orders_today: int = 0
    high_water_mark: float | None = None


class Candidate(BaseModel):
    """A trade idea produced by deterministic code (signals.py)."""

    symbol: str
    side: Side = "buy"
    ref_price: float
    stop: float
    target: float
    reason: str
    signal_data: dict = Field(default_factory=dict)


class Decision(BaseModel):
    """The LLM's verdict on one candidate. It can only approve, reject or shrink size."""

    symbol: str
    action: Literal["approve", "reject"]
    size_factor: float = Field(default=1.0, ge=0.0, le=1.0)
    rationale: str = ""


class Proposal(BaseModel):
    """A concrete order that must pass the risk engine before reaching a broker."""

    symbol: str
    side: Side
    quantity: float
    limit_price: float
    order_type: Literal["limit"] = "limit"
    stop_price: float | None = None
    target_price: float | None = None
    intent: Literal["entry", "exit"] = "entry"
    exit_reason: str | None = None
    thesis: str = ""


class Verdict(BaseModel):
    approved: bool
    reasons: list[str] = Field(default_factory=list)


class OrderResult(BaseModel):
    accepted: bool
    order_id: str | None = None
    status: str = ""
    warnings: list[str] = Field(default_factory=list)
    raw: dict = Field(default_factory=dict)


class EarningsInfo(BaseModel):
    symbol: str
    next_report: date | None = None
