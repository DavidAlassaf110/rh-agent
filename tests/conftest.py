from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from rh_agent.brokers import ShadowBroker
from rh_agent.config import RiskLimits, Strategy
from rh_agent.journal import Journal
from rh_agent.models import Candidate, Decision, EarningsInfo, Quote
from rh_agent.orchestrator import Deps
from rh_agent.safety import Alerts, KillSwitch

# Tuesday 2026-11-24 10:00 America/New_York (inside the 09:45-15:45 entry window)
NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


def uptrend_then_dip() -> list[float]:
    """250 bars rising 100 -> 200, then a sharp 8-day dip: RSI oversold, still above SMA200."""
    up = [100 + i * (100 / 249) for i in range(250)]
    dip = [198, 195, 192, 189, 187, 184, 182, 180]
    return up + dip


def quote(sym: str, mid: float, spread: float = 0.2) -> Quote:
    return Quote(symbol=sym, bid=round(mid - spread / 2, 2), ask=round(mid + spread / 2, 2), last=mid)


class FakeMarket:
    def __init__(self):
        self.quotes: dict[str, Quote] = {}
        self.closes: dict[str, list[float]] = {}
        self.earnings: dict[str, date | None] = {}

    async def get_quotes(self, symbols):
        return {s: self.quotes[s] for s in symbols if s in self.quotes}

    async def get_daily_closes(self, symbol):
        return self.closes.get(symbol, [])

    async def get_earnings(self, symbol, today):
        return EarningsInfo(symbol=symbol, next_report=self.earnings.get(symbol))


class FakeReviewer:
    def __init__(self, action: str = "approve", size_factor: float = 1.0):
        self.action = action
        self.size_factor = size_factor
        self.seen: list[Candidate] = []

    async def review(self, candidates, context):
        self.seen += candidates
        return [Decision(symbol=c.symbol, action=self.action, size_factor=self.size_factor, rationale="test")
                for c in candidates]


@pytest.fixture
def limits() -> RiskLimits:
    return RiskLimits()


@pytest.fixture
def strategy() -> Strategy:
    return Strategy(name="test", universe=["AAPL", "MSFT"])


@pytest.fixture
def make_deps(tmp_path: Path, limits: RiskLimits, strategy: Strategy):
    def _make(reviewer=None, counterfactual=True):
        journal = Journal(tmp_path / "journal.db")
        market = FakeMarket()
        deps = Deps(
            market=market,
            broker=ShadowBroker(journal, limits, "shadow"),
            reviewer=reviewer or FakeReviewer(),
            journal=journal,
            limits=limits,
            strategy=strategy,
            kill=KillSwitch(tmp_path),
            alerts=Alerts(),
            data_dir=tmp_path,
            counterfactual=ShadowBroker(journal, limits, "counterfactual") if counterfactual else None,
        )
        return deps, market

    return _make
