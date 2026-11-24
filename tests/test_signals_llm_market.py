from datetime import date

import pytest
from conftest import uptrend_then_dip

from rh_agent import signals
from rh_agent.config import ExitCfg, SignalCfg
from rh_agent.llm import parse_decisions
from rh_agent.market import _parse_closes, _parse_earnings, _parse_quotes, _parse_warnings
from rh_agent.models import Candidate
from rh_agent.robinhood import RobinhoodMCP, WriteBlocked


def test_rsi_extremes():
    assert signals.rsi([float(i) for i in range(30)]) == 100.0
    assert signals.rsi([float(30 - i) for i in range(30)]) == pytest.approx(0.0, abs=1e-9)
    assert signals.rsi([1.0] * 5) is None


def test_candidate_fires_on_dip_in_uptrend():
    closes = uptrend_then_dip()
    c = signals.generate("AAPL", closes, 179.0, SignalCfg(), ExitCfg())
    assert c is not None
    assert c.stop < 179.0 < c.target
    assert c.signal_data["rsi"] < 32


def test_no_candidate_below_trend_or_without_history():
    closes = uptrend_then_dip()
    assert signals.generate("AAPL", closes, 120.0, SignalCfg(), ExitCfg()) is None  # below SMA200
    assert signals.generate("AAPL", closes[:50], 179.0, SignalCfg(), ExitCfg()) is None


def _cands(*syms):
    return [Candidate(symbol=s, ref_price=100, stop=95, target=108, reason="t") for s in syms]


def test_llm_parse_fails_closed():
    raw = {"decisions": [
        {"symbol": "aapl", "action": "approve", "size_factor": 3, "rationale": "ok"},  # clamped to 1
        {"symbol": "TSLA", "action": "approve", "size_factor": 1, "rationale": "not a candidate"},
        {"symbol": "MSFT", "action": "buy-everything", "size_factor": 1, "rationale": "invalid action"},
    ]}
    out = {d.symbol: d for d in parse_decisions(raw, _cands("AAPL", "MSFT", "NVDA"))}
    assert set(out) == {"AAPL", "MSFT", "NVDA"}
    assert out["AAPL"].action == "approve" and out["AAPL"].size_factor == 1.0
    assert out["MSFT"].action == "reject"
    assert out["NVDA"].action == "reject"
    assert all(d.action == "reject" for d in parse_decisions(None, _cands("AAPL")))


def test_market_parsers_tolerate_common_shapes():
    q = _parse_quotes({"results": [{"symbol": "aapl", "bid_price": "189.9", "ask_price": "190.1",
                                    "last_trade_price": "190.0"}]})
    assert q["AAPL"].mid == pytest.approx(190.0)
    closes = _parse_closes({"results": [{"symbol": "AAPL", "historicals": [
        {"begins_at": "2026-11-20", "close_price": "2"}, {"begins_at": "2026-11-19", "close_price": "1"}]}]})
    assert closes == [1.0, 2.0]
    e = _parse_earnings([{"report": {"date": "2026-10-01"}}, {"report": {"date": "2027-01-28"}}], date(2026, 11, 24))
    assert e == date(2027, 1, 28)
    assert _parse_warnings({"warnings": [{"message": "Market is closed"}]}) == ["Market is closed"]
    assert _parse_warnings({"ok": True}) == []


class _FakeSession:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, args):
        self.calls.append(name)

        class R:
            is_error = False
            structured_content = {"id": "abc"}
            content = []
        return R()


async def _call(name, allow_write):
    rh = RobinhoodMCP(token_path=None)  # type: ignore[arg-type]
    rh.session = _FakeSession()  # type: ignore[assignment]
    return await rh.call(name, {}, allow_write=allow_write), rh.session.calls


def test_write_tools_need_explicit_permission():
    import asyncio

    with pytest.raises(WriteBlocked):
        asyncio.run(_call("place_equity_order", False))
    with pytest.raises(WriteBlocked):  # outside the agent's write allowlist even with permission
        asyncio.run(_call("place_option_order", True))
    out, calls = asyncio.run(_call("place_equity_order", True))
    assert out == {"id": "abc"} and calls == ["place_equity_order"]
    out, _ = asyncio.run(_call("get_equity_quotes", False))
    assert out == {"id": "abc"}
