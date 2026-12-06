"""The offline demo: simulated market, stand-in reviewer, and per-day decision caching."""

import asyncio
import sqlite3
from datetime import date, timedelta

import pytest
from conftest import NOW, FakeReviewer, quote, uptrend_then_dip

import rh_agent.simulate as simulate
from rh_agent.config import RiskLimits, Strategy
from rh_agent.llm import FAIL_CLOSED
from rh_agent.models import Candidate, Decision
from rh_agent.orchestrator import run_cycle
from rh_agent.simulate import EARNINGS_EVERY, HeuristicReviewer, SimulatedMarket, run_demo

STRATEGY = Strategy(name="t", universe=["X"])


def demo(tmp_path, seed=42, days=60):
    return asyncio.run(run_demo(days, seed, 10_000, tmp_path / "demo", RiskLimits(), STRATEGY))


def test_demo_is_reproducible_and_trades(tmp_path):
    a, b = demo(tmp_path, seed=42), demo(tmp_path, seed=42)
    assert a.shadow == b.shadow and a.counterfactual == b.counterfactual
    assert a.shadow.trades > 0
    assert a.trading_days == 60 and a.start == date(2026, 1, 5)


def test_demo_closes_its_journal(tmp_path, monkeypatch):
    # Windows refuses to delete an open file, so a journal left open made the next demo's
    # "start fresh" unlink fail. Checked through the connection so it fails on Linux too.
    opened = []

    class TrackingJournal(simulate.Journal):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            opened.append(self)

    monkeypatch.setattr(simulate, "Journal", TrackingJournal)
    demo(tmp_path, days=5)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):  # raised only by a closed connection
        opened[0].db.execute("SELECT 1")


def test_different_seeds_give_different_markets():
    m1, m2 = SimulatedMarket(["A"], seed=1), SimulatedMarket(["A"], seed=2)
    assert m1.history["A"] != m2.history["A"]
    assert len(m1.history["A"]) == 260


def test_simulated_quotes_are_sane():
    m = SimulatedMarket(["A", "B"], seed=3)
    m.start_day()
    m.step()
    q = asyncio.run(m.get_quotes(["A", "B", "NOPE"]))
    assert set(q) == {"A", "B"}
    for x in q.values():
        assert 0 < x.bid < x.ask and x.spread_pct < 0.002


def test_simulated_earnings_are_a_future_weekday():
    m = SimulatedMarket(["A"], seed=4)
    today = date(2026, 1, 5)
    d = asyncio.run(m.get_earnings("A", today)).next_report
    assert today <= d <= today + timedelta(days=EARNINGS_EVERY * 7 // 5 + 3)
    assert d.weekday() < 5


def _cand(rsi, ref=110.0, sma=100.0):
    return Candidate(symbol="X", ref_price=ref, stop=ref * 0.95, target=ref * 1.08, reason="t",
                     signal_data={"rsi": rsi, "sma": sma})


def test_heuristic_reviewer_rules():
    r = HeuristicReviewer()
    ctx = {"as_of": "2026-03-02T15:00:00+00:00", "next_earnings": {"X": "2026-06-01"}}
    review = lambda c, context=ctx: asyncio.run(r.review([c], context))[0]
    assert review(_cand(rsi=15)).action == "reject"                       # falling knife
    assert review(_cand(rsi=28)).action == "approve"                      # clean dip
    assert review(_cand(rsi=28)).size_factor == 1.0
    assert review(_cand(rsi=28, ref=102)).size_factor == 0.5              # within 3% of trend
    soon = {**ctx, "next_earnings": {"X": "2026-03-06"}}
    assert review(_cand(rsi=28), soon).action == "reject"                 # earnings in 4 days


def test_reviewer_asked_once_per_symbol_per_day(make_deps):
    class CountingReviewer(FakeReviewer):
        calls = 0

        async def review(self, candidates, context):
            CountingReviewer.calls += 1
            return await super().review(candidates, context)

    deps, market = make_deps(reviewer=CountingReviewer(action="reject"))
    market.closes["AAPL"] = uptrend_then_dip()
    market.quotes["AAPL"] = quote("AAPL", 179.0)
    for k in range(4):  # four cycles, same day
        asyncio.run(run_cycle(deps, NOW + timedelta(minutes=15 * k)))
    assert CountingReviewer.calls == 1
    asyncio.run(run_cycle(deps, NOW + timedelta(days=1)))  # next day: ask again
    assert CountingReviewer.calls == 2


def test_fail_closed_rejections_are_not_cached(make_deps):
    deps, _ = make_deps()
    cid = deps.journal.start_cycle("shadow", NOW)
    deps.journal.log_decision(cid, Decision(symbol="AAPL", action="reject", size_factor=0,
                                            rationale=f"{FAIL_CLOSED} LLM error: timeout"))
    assert deps.journal.decision_on("AAPL", NOW.date().isoformat()) is None
    deps.journal.log_decision(cid, Decision(symbol="AAPL", action="reject", size_factor=0, rationale="bad news"))
    assert deps.journal.decision_on("AAPL", NOW.date().isoformat()).rationale == "bad news"
