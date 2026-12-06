"""`rh-agent demo`: the real orchestrator, risk engine, brokers and journal running against a
simulated market, with no Robinhood account or API key.

- SimulatedMarket: seeded random prices for fake tickers, served through the same
  MarketData interface the Robinhood adapter implements.
- HeuristicReviewer: a few plain rules standing in for Claude, so the demo can show
  approve / reject / shrink decisions and the counterfactual comparison offline.

Prices are random. Nothing here says anything about how a real stock will behave.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from .brokers import ShadowBroker
from .config import RiskLimits, Strategy
from .journal import Journal
from .models import Candidate, Decision, EarningsInfo, Quote
from .orchestrator import Deps, run_cycle
from .report import Stats, stats
from .safety import Alerts, KillSwitch

ET = ZoneInfo("America/New_York")
DEMO_SYMBOLS = ["ALFA", "BRVO", "CHRL", "DLTA", "ECHO", "FXTR", "GOLF", "HTEL"]
DEMO_START = date(2026, 1, 5)  # a Monday
CYCLES_PER_DAY = 25            # every 15 minutes, 9:45 to 15:45 New York time
EARNINGS_EVERY = 63            # trading days, roughly once a quarter
DIP_PROB = 0.02                # chance per day that a selloff starts
DIP_DAYS = (4, 7)              # selloff length in days
DIP_SIZE = (0.012, 0.022)      # extra daily loss during a selloff


class SimulatedMarket:
    """Daily trend + noise, with occasional multi-day selloffs (which is what makes the dip
    signal fire). Each trading day is split into CYCLES_PER_DAY intraday steps."""

    def __init__(self, symbols: list[str], seed: int, history_days: int = 260, spread_pct: float = 0.0008):
        self.rng = random.Random(seed)
        self.symbols = symbols
        self.spread_pct = spread_pct
        # Base trend plus enough extra drift to make up for the average selloff, so prices
        # keep trending up overall (the situation this strategy is designed for).
        dip_drag = DIP_PROB * sum(DIP_DAYS) / 2 * sum(DIP_SIZE) / 2
        self.drift = {s: self.rng.uniform(0.0004, 0.0012) + dip_drag for s in symbols}
        self.vol = {s: self.rng.uniform(0.009, 0.015) for s in symbols}
        self.earnings_offset = {s: self.rng.randrange(EARNINGS_EVERY) for s in symbols}
        self.dip_left = {s: 0 for s in symbols}
        self.day_index = 0
        self.history: dict[str, list[float]] = {}
        for s in symbols:
            p, closes = self.rng.uniform(20, 150), []
            for _ in range(history_days):
                p *= 1 + self._daily_return(s)
                closes.append(round(p, 2))
            self.history[s] = closes
        self.price = {s: self.history[s][-1] for s in symbols}
        self._step_mu: dict[str, float] = {}
        self._step_sigma: dict[str, float] = {}

    def _daily_return(self, s: str) -> float:
        if self.dip_left[s] == 0 and self.rng.random() < DIP_PROB:
            self.dip_left[s] = self.rng.randint(*DIP_DAYS)
        r = self.rng.gauss(self.drift[s], self.vol[s])
        if self.dip_left[s]:
            r -= self.rng.uniform(*DIP_SIZE)
            self.dip_left[s] -= 1
        return r

    def start_day(self) -> None:
        for s in self.symbols:
            day_r = self._daily_return(s)
            self._step_mu[s] = day_r / CYCLES_PER_DAY
            self._step_sigma[s] = self.vol[s] / math.sqrt(CYCLES_PER_DAY) / 2

    def step(self) -> None:
        for s in self.symbols:
            self.price[s] = max(1.0, self.price[s] * (1 + self.rng.gauss(self._step_mu[s], self._step_sigma[s])))

    def end_day(self) -> None:
        for s in self.symbols:
            self.history[s].append(round(self.price[s], 2))
        self.day_index += 1

    # ---- MarketData interface ----
    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        out = {}
        for s in symbols:
            if s in self.price:
                p = self.price[s]
                out[s] = Quote(symbol=s, bid=round(p * (1 - self.spread_pct / 2), 2),
                               ask=round(p * (1 + self.spread_pct / 2), 2), last=round(p, 2))
        return out

    async def get_daily_closes(self, symbol: str) -> list[float]:
        return list(self.history.get(symbol, []))

    async def get_earnings(self, symbol: str, today: date) -> EarningsInfo:
        left = (EARNINGS_EVERY - (self.day_index + self.earnings_offset[symbol]) % EARNINGS_EVERY) % EARNINGS_EVERY
        d = today
        while left > 0:
            d += timedelta(days=1)
            if d.weekday() < 5:
                left -= 1
        return EarningsInfo(symbol=symbol, next_report=d)


class HeuristicReviewer:
    """Offline stand-in for the Claude reviewer. Same interface, plain rules:
    - reject RSI below 20 ("falling knife": the drop may have a real cause)
    - reject if earnings are 7 or fewer days away (stricter than the risk engine's 3)
    - approve at half size if price is within 3% of the trend line (weak trend)
    - otherwise approve at full size"""

    async def review(self, candidates: list[Candidate], context: dict) -> list[Decision]:
        today = date.fromisoformat(str(context.get("as_of", ""))[:10]) if context.get("as_of") else None
        earnings = context.get("next_earnings", {})
        out = []
        for c in candidates:
            rsi = c.signal_data.get("rsi")
            sma = c.signal_data.get("sma")
            report = earnings.get(c.symbol)
            days_to_report = (date.fromisoformat(report) - today).days if report and today else None
            if rsi is not None and rsi < 20:
                d = Decision(symbol=c.symbol, action="reject", size_factor=0,
                             rationale=f"RSI {rsi:.0f} is below 20; the drop may have a real cause")
            elif days_to_report is not None and days_to_report <= 7:
                d = Decision(symbol=c.symbol, action="reject", size_factor=0,
                             rationale=f"earnings in {days_to_report} days")
            elif sma and (c.ref_price - sma) / sma < 0.03:
                d = Decision(symbol=c.symbol, action="approve", size_factor=0.5,
                             rationale="price is within 3% of the trend line; half size")
            else:
                d = Decision(symbol=c.symbol, action="approve", size_factor=1.0, rationale="clean dip in an uptrend")
            out.append(d)
        return out


class _QuietAlerts(Alerts):
    def __init__(self) -> None:
        self.url = ""
        self.sent = []

    def send(self, text: str) -> None:
        self.sent.append(text)


@dataclass
class DemoResult:
    seed: int
    trading_days: int
    start: date
    end: date
    shadow: Stats
    counterfactual: Stats
    decisions: dict[str, int] = field(default_factory=dict)
    halted: str | None = None
    db_path: Path | None = None
    open_positions: list[str] = field(default_factory=list)


def trading_days_from(start: date, n: int) -> list[date]:
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


async def run_demo(days: int, seed: int, equity: float, workdir: Path, limits: RiskLimits, strategy: Strategy,
                   on_event: Callable[[date, str], None] | None = None) -> DemoResult:
    if days < 1:
        raise ValueError("days must be at least 1")
    if equity <= 0:
        raise ValueError("equity must be positive")
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "demo.db"
    db_path.unlink(missing_ok=True)  # each demo starts fresh so the same seed gives the same result
    kill = KillSwitch(workdir)
    kill.reset()

    # Scale the dollar daily-loss limit with the demo's account size; everything else is as configured.
    scale = equity / limits.paper_equity if limits.paper_equity > 0 else 1.0
    limits = limits.model_copy(update={"mode": "shadow", "paper_equity": equity,
                                       "max_daily_loss_usd": limits.max_daily_loss_usd * scale,
                                       "allowed_symbols": [], "blocked_symbols": []})
    strategy = strategy.model_copy(update={"universe": DEMO_SYMBOLS})
    journal = Journal(db_path, fast=True)
    # Close the journal even on error: Windows can't delete an open file, so the next demo's
    # unlink above would fail.
    try:
        market = SimulatedMarket(DEMO_SYMBOLS, seed)
        deps = Deps(market=market, broker=ShadowBroker(journal, limits, "shadow"),
                    reviewer=HeuristicReviewer(), journal=journal, limits=limits, strategy=strategy,
                    kill=kill, alerts=_QuietAlerts(), data_dir=workdir, counterfactual=ShadowBroker(journal, limits, "counterfactual"))

        calendar = trading_days_from(DEMO_START, days)
        halted = None
        for day in calendar:
            market.start_day()
            for k in range(CYCLES_PER_DAY):
                market.step()
                now = datetime.combine(day, time(9, 45), tzinfo=ET) + timedelta(minutes=15 * k)
                rep = await run_cycle(deps, now.astimezone(timezone.utc))
                if on_event:
                    for ev in rep.events:
                        if ev.startswith("[shadow]") and ("BOUGHT" in ev or "SOLD" in ev):
                            on_event(day, ev)
                if rep.status == "halted":
                    halted = "; ".join(rep.notes)
                    break
            market.end_day()
            if halted:
                break

        decisions = {row[0]: row[1] for row in journal.db.execute(
            """SELECT label, COUNT(*) FROM (
                 SELECT DISTINCT substr(c.ts,1,10) AS day, d.symbol,
                   CASE WHEN d.action='reject' THEN 'rejected'
                        WHEN d.size_factor < 1 THEN 'approved at reduced size' ELSE 'approved' END AS label
                 FROM decisions d JOIN cycles c ON c.id = d.cycle_id)
               GROUP BY label""")}
        return DemoResult(seed=seed, trading_days=len(calendar), start=calendar[0], end=calendar[-1],
                          shadow=stats(journal, "shadow"), counterfactual=stats(journal, "counterfactual"),
                          decisions=decisions, halted=halted, db_path=db_path,
                          open_positions=sorted(journal.positions("shadow")))
    finally:
        journal.db.close()
