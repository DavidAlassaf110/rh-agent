"""End-to-end shadow cycles with fake market data and a fake LLM."""

import asyncio
from datetime import datetime, timedelta, timezone

from conftest import NOW, FakeReviewer, quote, uptrend_then_dip

from rh_agent.models import Quote
from rh_agent.orchestrator import run_cycle
from rh_agent.report import stats


def run(deps, now=NOW, force=False):
    return asyncio.run(run_cycle(deps, now, force))


def setup_dip(market):
    market.closes["AAPL"] = uptrend_then_dip()
    market.closes["MSFT"] = [100 + i * 0.1 for i in range(260)]  # steady uptrend, no signal
    market.quotes["AAPL"] = quote("AAPL", 179.0)
    market.quotes["MSFT"] = quote("MSFT", 126.0)


def test_full_round_trip_to_target(make_deps):
    deps, market = make_deps()
    setup_dip(market)

    rep = run(deps)
    assert rep.status == "ok", rep.notes
    assert [c.symbol for c in rep.candidates] == ["AAPL"]
    assert [p.symbol for p in rep.submitted] == ["AAPL"]
    pos = deps.journal.positions("shadow")["AAPL"]
    assert pos.quantity == 1 and pos.stop and pos.target

    # Price runs through the target -> exit at the bid
    market.quotes["AAPL"] = quote("AAPL", pos.target + 1)
    rep = run(deps, NOW + timedelta(hours=1))
    assert rep.status == "ok", rep.notes
    assert "AAPL" not in deps.journal.positions("shadow")
    s = stats(deps.journal, "shadow")
    assert s.trades == 1 and s.wins == 1 and s.total_pnl > 0
    assert any("SOLD" in a for a in deps.alerts.sent)


def test_stop_loss_exit(make_deps):
    deps, market = make_deps()
    setup_dip(market)
    run(deps)
    pos = deps.journal.positions("shadow")["AAPL"]
    market.quotes["AAPL"] = quote("AAPL", pos.stop - 1)
    run(deps, NOW + timedelta(hours=1))
    trade = deps.journal.trades("shadow")[0]
    assert trade["exit_reason"] == "stop" and trade["pnl"] < 0


def test_llm_rejection_goes_to_counterfactual_only(make_deps):
    deps, market = make_deps(reviewer=FakeReviewer(action="reject"))
    setup_dip(market)
    rep = run(deps)
    assert rep.submitted == []
    assert deps.journal.positions("shadow") == {}
    assert "AAPL" in deps.journal.positions("counterfactual")


def test_kill_switch_blocks_everything(make_deps):
    deps, market = make_deps()
    setup_dip(market)
    deps.kill.trip("test")
    rep = run(deps)
    assert rep.status == "halted"
    assert deps.journal.positions("shadow") == {}


def test_market_closed_skips_unless_forced(make_deps):
    deps, market = make_deps()
    setup_dip(market)
    saturday = datetime(2026, 11, 28, 16, 0, tzinfo=timezone.utc)
    assert run(deps, saturday).status == "skipped"
    rep = run(deps, saturday, force=True)  # forced runs still obey the risk engine's window
    assert rep.status == "ok" and rep.submitted == []


def test_drawdown_trips_kill_switch(make_deps):
    deps, market = make_deps()
    setup_dip(market)
    deps.journal.record_equity("shadow", 2000.0, NOW - timedelta(days=1))  # fake high-water mark
    rep = run(deps)
    assert rep.status == "halted"
    assert deps.kill.active()


def test_repeated_errors_trip_kill_switch(make_deps):
    deps, market = make_deps()

    async def boom(symbols):
        raise RuntimeError("robinhood down")

    market.get_quotes = boom
    for i in range(3):
        assert run(deps, NOW + timedelta(minutes=15 * i)).status == "error"
    assert deps.kill.active()


def test_sub_penny_quotes_still_fill(make_deps):
    deps, market = make_deps()
    setup_dip(market)
    market.quotes["AAPL"] = Quote(symbol="AAPL", bid=178.9049, ask=179.1051, last=179.0)
    run(deps)
    assert "AAPL" in deps.journal.positions("shadow")  # buy limit rounded up to the cent


def test_unfilled_exit_is_repriced_next_cycle(make_deps):
    deps, market = make_deps()
    setup_dip(market)
    run(deps)
    pos = deps.journal.positions("shadow")["AAPL"]
    # Stop hit, but the shadow fill check sees a lower bid than the exit limit -> no fill
    stop_q = quote("AAPL", pos.stop - 1)
    market.quotes["AAPL"] = stop_q
    deps.broker.sync = _no_fill_once(deps.broker.sync)
    run(deps, NOW + timedelta(minutes=15))
    assert "AAPL" in deps.journal.positions("shadow")
    # Next cycle (> stale_order_minutes later) the stale exit is cancelled and re-submitted
    market.quotes["AAPL"] = quote("AAPL", pos.stop - 2)
    run(deps, NOW + timedelta(minutes=45))
    assert "AAPL" not in deps.journal.positions("shadow")
    assert deps.journal.trades("shadow")[0]["exit_reason"] == "stop"


def _no_fill_once(real_sync):
    calls = {"n": 0}

    async def wrapped(quotes, now):
        calls["n"] += 1
        if calls["n"] <= 2:  # both syncs of the next cycle see no fill
            return []
        return await real_sync(quotes, now)
    return wrapped
