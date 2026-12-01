"""Backtest engine and CSV loading. The small series below are worked out by hand in the
comments so the expected numbers can be checked without trusting the code."""

from datetime import date, timedelta

import pytest

from rh_agent.backtest import Bar, DataError, load_csv, run_backtest
from rh_agent.config import ExitCfg, RiskLimits, SignalCfg, Strategy

# Tiny settings so a dozen prices are enough:
# RSI(2) below 30 while price is above the 8-day average; stop 5%, target 8%, 10-day time stop.
TINY = Strategy(
    name="tiny", universe=["T"],
    signal=SignalCfg(rsi_period=2, entry_rsi_below=30, trend_sma=8, min_bars=8),
    exit=ExitCfg(stop_pct=0.05, target_pct=0.08, max_hold_days=10),
)
LIMITS = RiskLimits()  # 1% risk per trade, 20% max position, $1,000 equity below

# Climb +2/day from 100 to 120, then two -2 days.
# On the second dip day (116): RSI(2) gains/losses go 2/0 -> 1/1 -> 0.5/1.5, RS = 1/3,
# RSI = 25 < 30. The 8-day average of 108..120,118 is 114.5 and 116 > 114.5, so we buy at 116.
# Stop = 116 * 0.95 = 110.20, target = 116 * 1.08 = 125.28.
# Size: $10 risk / $5.80 stop distance = 1.72 shares; 20% cap = $200 / 116 = 1.72 -> 1 share.
SETUP = [100, 102, 104, 106, 108, 110, 112, 114, 116, 118, 120, 118, 116]


def bars(closes):
    start = date(2025, 1, 6)
    return [Bar(start + timedelta(days=i), float(c)) for i, c in enumerate(closes)]


def test_target_exit_hand_checked():
    r = run_backtest(bars(SETUP + [120, 124, 126]), "T", TINY, LIMITS, equity=1000, slippage_bps=0)
    assert len(r.trades) == 1
    t = r.trades[0]
    assert (t["qty"], t["entry"], t["exit"], t["reason"]) == (1, 116.0, 126.0, "target")
    assert t["pnl"] == 10.0
    assert r.final_equity == 1010.0
    assert r.stats.win_rate == 1.0


def test_stop_exit_hand_checked():
    # 110 <= 110.20 stop -> sell at 110, lose $6. Then 110 is below the 8-day average, so no re-entry.
    r = run_backtest(bars(SETUP + [113, 110, 111]), "T", TINY, LIMITS, equity=1000, slippage_bps=0)
    assert [(t["exit"], t["pnl"], t["reason"]) for t in r.trades] == [(110.0, -6.0, "stop")]
    assert r.final_equity == 994.0


def test_time_exit_after_max_hold_days():
    # Flat at 117 (between stop and target) -> exits on the 10th day held
    r = run_backtest(bars(SETUP + [117] * 12), "T", TINY, LIMITS, equity=1000, slippage_bps=0)
    t = r.trades[0]
    assert t["reason"] == "time"
    assert (t["exit_day"] - t["entry_day"]).days == 10
    assert t["pnl"] == 1.0


def test_slippage_works_against_you():
    # Entry 116 * 1.01 = 117.16, exit 126 * 0.99 = 124.74, P&L = 7.58 (vs 10.00 without slippage)
    r = run_backtest(bars(SETUP + [120, 124, 126]), "T", TINY, LIMITS, equity=1000, slippage_bps=100)
    t = r.trades[0]
    assert (t["entry"], t["exit"], t["pnl"]) == (117.16, 124.74, 7.58)


def test_open_position_closed_at_end_of_data():
    r = run_backtest(bars(SETUP + [118]), "T", TINY, LIMITS, equity=1000, slippage_bps=0)
    assert [(t["reason"], t["pnl"]) for t in r.trades] == [("end of data", 2.0)]


def test_no_trade_when_dip_breaks_the_trend():
    # Same dip but from a flat market: price falls below the 8-day average, so no entry.
    r = run_backtest(bars([110] * 11 + [108, 106, 108, 110]), "T", TINY, LIMITS, slippage_bps=0)
    assert r.trades == [] and r.final_equity == 1000.0


def test_too_little_data_is_a_clear_error():
    with pytest.raises(DataError, match="need at least 9 daily rows"):
        run_backtest(bars(SETUP[:8]), "T", TINY, LIMITS)


def test_bad_settings_rejected():
    with pytest.raises(DataError, match="equity"):
        run_backtest(bars(SETUP), "T", TINY, LIMITS, equity=0)
    with pytest.raises(DataError, match="slippage"):
        run_backtest(bars(SETUP), "T", TINY, LIMITS, slippage_bps=-1)


# ---- CSV loading -------------------------------------------------------------------------

def write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return p


def test_load_simple_csv_sorts_and_names_symbol_from_file(tmp_path):
    p = write(tmp_path, "abc.csv", "date,close\n2025-01-03,11\n2025-01-02,10\n")
    assert load_csv(p) == {"ABC": [Bar(date(2025, 1, 2), 10.0), Bar(date(2025, 1, 3), 11.0)]}


def test_load_yahoo_export_prefers_adj_close_and_skips_nulls(tmp_path):
    p = write(tmp_path, "x.csv",
              "Date,Open,High,Low,Close,Adj Close,Volume\n"
              "2025-01-02,1,1,1,10.5,10.0,100\n"
              "2025-01-03,null,null,null,null,null,null\n"
              "2025-01-06,1,1,1,11.5,11.0,100\n")
    assert [b.close for b in load_csv(p)["X"]] == [10.0, 11.0]


def test_load_multi_symbol_csv(tmp_path):
    p = write(tmp_path, "many.csv", "date,symbol,close\n2025-01-02,aaa,1\n2025-01-02,BBB,2\n2025-01-03,AAA,3\n")
    data = load_csv(p)
    assert set(data) == {"AAA", "BBB"}
    assert [b.close for b in data["AAA"]] == [1.0, 3.0]


@pytest.mark.parametrize("text, message", [
    ("day,price\n2025-01-02,1\n", "needs a 'date' column"),
    ("date,close\n2025-01-02,abc\n", "line 2: close 'abc' is not a number"),
    ("date,close\n2025-01-02,1\n01/03/2025,2\n", "line 3: date '01/03/2025' is not YYYY-MM-DD"),
    ("date,close\n2025-01-02,-5\n", "line 2: close must be positive"),
    ("date,close\n", "no price rows"),
    ("", "needs a 'date' column"),
])
def test_bad_csv_files_give_specific_errors(tmp_path, text, message):
    with pytest.raises(DataError, match=message):
        load_csv(write(tmp_path, "bad.csv", text))


def test_missing_file_and_folder(tmp_path):
    with pytest.raises(DataError, match="file not found"):
        load_csv(tmp_path / "nope.csv")
    with pytest.raises(DataError, match="is a folder"):
        load_csv(tmp_path)


def test_bundled_sample_files_load():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "sample_data"
    for name in ("DEMO_UPTREND.csv", "DEMO_ROLLOVER.csv", "DEMO_YAHOO.csv"):
        (sym, rows), = load_csv(root / name).items()
        assert sym == name.removesuffix(".csv") and len(rows) >= 500


def test_signal_sees_past_closes_plus_today_only(monkeypatch):
    """Guards against lookahead and double-counting today's close. Added after a mutation
    check showed the other tests still passed when the history accidentally included today."""
    from rh_agent import signals

    seen = []

    def spy(symbol, history, last, sig, ex):
        seen.append((list(history), last))
        return None

    monkeypatch.setattr(signals, "generate", spy)
    closes = [float(c) for c in SETUP]
    run_backtest(bars(closes), "T", TINY, LIMITS)
    assert len(seen) == len(closes) - TINY.signal.min_bars
    for history, last in seen:
        assert history == closes[:len(history)]
        assert last == closes[len(history)]
