"""Command-line behaviour: real commands on bundled data, and clean errors for bad input."""

from pathlib import Path

import pytest

from rh_agent import cli, config
from rh_agent.config import ConfigError, RiskLimits, Strategy

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "sample_data"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Every CLI test gets its own data folder and never sees a real .env or API key."""
    monkeypatch.setenv("RH_AGENT_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("RH_AGENT_KILL", raising=False)
    monkeypatch.setattr(config, "load_env", lambda path=None: None)
    monkeypatch.setattr(config, "ROOT", ROOT)


def run(capsys, *argv):
    cli.main(list(argv))
    return capsys.readouterr().out


def fails(capsys, *argv) -> str:
    with pytest.raises(SystemExit) as exc:
        cli.main(list(argv))
    assert exc.value.code != 0
    err = capsys.readouterr().err
    return f"{exc.value.code} {err}"


def test_backtest_on_sample_file(capsys):
    out = run(capsys, "backtest", str(SAMPLE / "DEMO_UPTREND.csv"), "--trades")
    assert "== DEMO_UPTREND: 2023-10-23 to 2025-11-24 (546 trading days) ==" in out
    assert "trades 4  wins 2  losses 2  win rate 50.0%" in out
    assert "too few to judge" in out


def test_backtest_several_files_including_yahoo_format(capsys):
    out = run(capsys, "backtest", str(SAMPLE / "DEMO_ROLLOVER.csv"), str(SAMPLE / "DEMO_YAHOO.csv"))
    assert "== DEMO_ROLLOVER" in out and "== DEMO_YAHOO" in out


def test_backtest_errors_are_one_line_messages(capsys, tmp_path):
    assert "file not found" in fails(capsys, "backtest", str(tmp_path / "missing.csv"))
    bad = tmp_path / "bad.csv"
    bad.write_text("date,close\n2025-01-02,twelve\n")
    assert "line 2: close 'twelve' is not a number" in fails(capsys, "backtest", str(bad))
    assert "must be a positive number" in fails(capsys, "backtest", str(bad), "--equity", "-5")
    assert "can't be negative" in fails(capsys, "backtest", str(bad), "--slippage-bps", "-1")


def test_demo_runs_offline(capsys):
    out = run(capsys, "demo", "--days", "10", "--quiet")
    assert "Prices are random, not real." in out
    assert "Ran 10 trading days (2026-01-05 to 2026-01-16)." in out
    assert "== shadow ==" in out and "== counterfactual ==" in out


def test_demo_rejects_bad_numbers(capsys):
    assert "must be 1 or more" in fails(capsys, "demo", "--days", "0")
    assert "is not a whole number" in fails(capsys, "demo", "--days", "ten")
    assert "must be a positive number" in fails(capsys, "demo", "--equity", "0")


def test_report_reads_demo_journal_and_explains_missing_one(capsys, tmp_path):
    run(capsys, "demo", "--days", "5", "--quiet")
    db = tmp_path / "data" / "demo" / "demo.db"
    assert "Go-live gate" in run(capsys, "report", "--db", str(db))
    assert "no journal at" in fails(capsys, "report", "--db", str(tmp_path / "nope.db"))


def test_live_commands_explain_what_is_missing(capsys):
    assert "rh-agent auth" in fails(capsys, "tools")
    assert "ANTHROPIC_API_KEY is not set" in fails(capsys, "run-once")


def test_kill_resume_status(capsys):
    assert "Kill switch ON" in run(capsys, "kill", "testing")
    assert "kill switch: ON - testing" in run(capsys, "status")
    run(capsys, "resume")
    assert "kill switch: off" in run(capsys, "status")


# ---- config validation -------------------------------------------------------------------

def write(tmp_path, text):
    p = tmp_path / "cfg.yaml"
    p.write_text(text)
    return p


def test_typo_in_risk_config_is_an_error_not_ignored(tmp_path):
    with pytest.raises(ConfigError, match="max_positons: unknown setting"):
        config.load_limits(write(tmp_path, "max_positons: 3\n"))


def test_impossible_risk_values_rejected(tmp_path):
    with pytest.raises(ConfigError, match="2 problem") as e:
        config.load_limits(write(tmp_path, "max_positions: 0\nrisk_per_trade_pct: 0.5\n"))
    assert "max_positions" in str(e.value) and "risk_per_trade_pct" in str(e.value)
    with pytest.raises(ConfigError, match="start must be before end"):
        config.load_limits(write(tmp_path, "trading_window: {start: '16:00', end: '09:30'}\n"))
    with pytest.raises(ConfigError, match="not a time zone"):
        config.load_limits(write(tmp_path, "trading_window: {tz: 'Mars/Olympus'}\n"))


def test_broken_yaml_and_wrong_shape(tmp_path):
    with pytest.raises(ConfigError, match=r"line \d+\): not valid YAML"):
        config.load_strategy(write(tmp_path, "universe: [AAPL\nsignal: {\n"))
    with pytest.raises(ConfigError, match="setting: value"):
        config.load_strategy(write(tmp_path, "- just\n- a list\n"))
    with pytest.raises(ConfigError, match="min_bars"):
        config.load_strategy(write(tmp_path, "signal: {trend_sma: 300, min_bars: 210}\n"))


def test_missing_config_falls_back_to_defaults(tmp_path, capsys):
    assert config.load_limits(tmp_path / "none.yaml") == RiskLimits()
    assert config.load_strategy(tmp_path / "none.yaml") == Strategy()
    assert "using built-in defaults" in capsys.readouterr().err


def test_bundled_config_files_are_valid():
    config.load_limits(ROOT / "config" / "risk.yaml")
    config.load_strategy(ROOT / "config" / "strategy.yaml")
