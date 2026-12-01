"""Offline backtest of the code-only signal on daily closing prices from a CSV file.

No Robinhood account or API key needed. It uses the same signal (signals.py), position
sizing (risk.position_size) and stats (report.py) as the live agent, so a backtest and a
shadow run are measured the same way.

Simplifications (also listed in the README):
- Daily closes only. Entries, stops and targets are checked at the close, so an intraday
  stop-out is missed and a gap through a stop exits at the (worse) close.
- The LLM reviewer is not part of a backtest: the model may already know how those days
  turned out, which would make the results look better than they could be live.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from pathlib import Path

from . import risk, signals
from .config import RiskLimits, Strategy
from .journal import Journal
from .report import Stats, stats

MODE = "backtest"
CLOSE_COLUMNS = ("adj close", "adj_close", "adjclose", "close", "close_price", "price")


class DataError(ValueError):
    """Problem with a price file the user supplied. The message is shown as-is."""


@dataclass(frozen=True)
class Bar:
    day: date
    close: float


@dataclass
class BacktestResult:
    symbol: str
    start: date
    end: date
    bars: int
    stats: Stats
    starting_equity: float
    final_equity: float
    buy_hold_pct: float
    trades: list[dict] = field(default_factory=list)

    @property
    def return_pct(self) -> float:
        return (self.final_equity - self.starting_equity) / self.starting_equity


def load_csv(path: Path | str) -> dict[str, list[Bar]]:
    """Read daily prices. Accepts `date,close`, `date,symbol,close`, or a Yahoo Finance export
    (`Date,Open,High,Low,Close,Adj Close,Volume`, where Adj Close is preferred).
    Rows with an empty or `null` close (Yahoo uses these for missing days) are skipped.
    Returns bars per symbol, oldest first."""
    path = Path(path)
    if not path.exists():
        raise DataError(f"file not found: {path}")
    if path.is_dir():
        raise DataError(f"{path} is a folder; pass a .csv file")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise DataError(f"{path} is not a text CSV file") from None

    reader = csv.DictReader(text.splitlines())
    headers = {h.strip().lower(): h for h in (reader.fieldnames or [])}
    date_col = headers.get("date")
    close_col = next((headers[c] for c in CLOSE_COLUMNS if c in headers), None)
    symbol_col = headers.get("symbol") or headers.get("ticker")
    if not date_col or not close_col:
        found = ", ".join(reader.fieldnames or []) or "no header row"
        raise DataError(f"{path.name}: needs a 'date' column and a 'close' (or 'Adj Close') column; found: {found}")

    default_symbol = path.stem.upper()
    by_symbol: dict[str, dict[date, float]] = {}
    for line_no, row in enumerate(reader, start=2):  # line 1 is the header
        raw_date = (row.get(date_col) or "").strip()
        raw_close = (row.get(close_col) or "").strip()
        if not raw_date and not raw_close:
            continue  # blank line
        if raw_close.lower() in ("", "null", "nan", "n/a"):
            continue
        try:
            day = date.fromisoformat(raw_date[:10])
        except ValueError:
            raise DataError(f"{path.name} line {line_no}: date {raw_date!r} is not YYYY-MM-DD") from None
        try:
            close = float(raw_close.replace(",", "").replace("$", ""))
        except ValueError:
            raise DataError(f"{path.name} line {line_no}: close {raw_close!r} is not a number") from None
        if close <= 0:
            raise DataError(f"{path.name} line {line_no}: close must be positive, got {close}")
        sym = ((row.get(symbol_col) or "").strip().upper() if symbol_col else "") or default_symbol
        by_symbol.setdefault(sym, {})[day] = close  # a repeated date keeps the last value

    if not by_symbol:
        raise DataError(f"{path.name}: no price rows found")
    return {s: [Bar(d, c) for d, c in sorted(rows.items())] for s, rows in by_symbol.items()}


def _ts(day: date) -> datetime:
    return datetime.combine(day, time(21, 0), tzinfo=timezone.utc)  # ~4pm New York


def run_backtest(bars: list[Bar], symbol: str, strategy: Strategy, limits: RiskLimits,
                 equity: float = 1000.0, slippage_bps: float = 5.0) -> BacktestResult:
    """Walk forward one day at a time; one position at most. Slippage is applied against you
    on both entry and exit."""
    if equity <= 0:
        raise DataError("starting equity must be positive")
    if slippage_bps < 0:
        raise DataError("slippage can't be negative")
    need = strategy.signal.min_bars + 1
    if len(bars) < need:
        raise DataError(
            f"{symbol}: need at least {need} daily rows ({strategy.signal.min_bars} for the "
            f"{strategy.signal.trend_sma}-day trend plus one to trade), got {len(bars)}"
        )

    journal = Journal(":memory:")
    slip = slippage_bps / 10_000
    closes = [b.close for b in bars]
    cash = equity
    pos: dict | None = None
    trades: list[dict] = []

    for i in range(strategy.signal.min_bars, len(bars)):
        day, price = bars[i].day, closes[i]

        if pos is not None:
            held_days = i - pos["entry_i"]
            if price <= pos["stop"]:
                reason = "stop"
            elif price >= pos["target"]:
                reason = "target"
            elif held_days >= strategy.exit.max_hold_days:
                reason = "time"
            else:
                reason = None
            if reason:
                cash += _close(journal, pos, symbol, price * (1 - slip), day, reason, trades)
                pos = None

        if pos is None:
            cand = signals.generate(symbol, closes[:i], price, strategy.signal, strategy.exit)
            if cand is not None:
                entry = price * (1 + slip)
                qty = risk.position_size(cash, entry, cand.stop, limits)
                if qty > 0:
                    pos = {"qty": qty, "entry": entry, "stop": cand.stop, "target": cand.target,
                           "entry_i": i, "entry_day": day}

        marked = cash + ((price - pos["entry"]) * pos["qty"] if pos else 0.0)
        journal.record_equity(MODE, marked, _ts(day))

    if pos is not None:  # close anything still open on the last day
        cash += _close(journal, pos, symbol, closes[-1] * (1 - slip), bars[-1].day, "end of data", trades)

    first = closes[strategy.signal.min_bars]
    return BacktestResult(
        symbol=symbol, start=bars[strategy.signal.min_bars].day, end=bars[-1].day,
        bars=len(bars) - strategy.signal.min_bars, stats=stats(journal, MODE),
        starting_equity=equity, final_equity=round(cash, 2),
        buy_hold_pct=(closes[-1] - first) / first, trades=trades,
    )


def _close(journal: Journal, pos: dict, symbol: str, exit_price: float, day: date, reason: str,
           trades: list[dict]) -> float:
    pnl = journal.record_trade(MODE, symbol, pos["qty"], pos["entry"], exit_price, _ts(pos["entry_day"]),
                               _ts(day), reason)
    trades.append({"entry_day": pos["entry_day"], "exit_day": day, "qty": pos["qty"],
                   "entry": round(pos["entry"], 2), "exit": round(exit_price, 2), "pnl": pnl, "reason": reason})
    return pnl


def format_result(r: BacktestResult, show_trades: bool = False) -> str:
    s = r.stats
    lines = [
        f"== {r.symbol}: {r.start} to {r.end} ({r.bars} trading days) ==",
        f"trades {s.trades}  wins {s.wins}  losses {s.losses}  win rate {s.win_rate:.1%}",
        f"avg win ${s.avg_win:.2f}  avg loss ${s.avg_loss:.2f}  expectancy ${s.expectancy:.2f}/trade",
        f"profit factor {_pf(s.profit_factor)}  max drawdown {s.max_drawdown_pct:.1%}",
        f"equity ${r.starting_equity:,.2f} -> ${r.final_equity:,.2f} ({r.return_pct:+.1%})  "
        f"buy & hold {r.buy_hold_pct:+.1%}",
    ]
    if s.trades == 0:
        lines.append("no trades: the signal never fired, or every signal sized to 0 shares")
    if show_trades and r.trades:
        lines.append(f"{'entry':<11} {'exit':<11} {'qty':>6} {'in':>9} {'out':>9} {'P&L':>9}  reason")
        for t in r.trades:
            lines.append(f"{t['entry_day']!s:<11} {t['exit_day']!s:<11} {t['qty']:>6g} {t['entry']:>9.2f} "
                         f"{t['exit']:>9.2f} {t['pnl']:>+9.2f}  {t['reason']}")
    return "\n".join(lines)


def _pf(pf: float) -> str:
    return "n/a (no losses)" if pf == float("inf") else f"{pf:.2f}"
