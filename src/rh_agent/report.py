"""Performance stats from the journal, plus the go-live gate from GAMEPLAN.md."""

from __future__ import annotations

from dataclasses import dataclass

from .journal import Journal

# Go-live gate (GAMEPLAN.md, Phase 3). Edit here and in the plan together.
GATE = {
    "min_trades": 30,
    "min_expectancy": 0.0,        # $ per trade, after the conservative shadow fills
    "min_profit_factor": 1.2,
    "max_drawdown_pct": 0.10,
}


@dataclass
class Stats:
    trades: int
    wins: int
    losses: int
    win_rate: float
    avg_win: float
    avg_loss: float
    expectancy: float
    profit_factor: float
    total_pnl: float
    max_drawdown_pct: float
    by_exit: dict[str, int]


def stats(journal: Journal, mode: str) -> Stats:
    rows = journal.trades(mode)
    pnls = [r["pnl"] for r in rows]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    n = len(pnls)
    gross_win, gross_loss = sum(wins), -sum(losses)
    by_exit: dict[str, int] = {}
    for r in rows:
        by_exit[r["exit_reason"]] = by_exit.get(r["exit_reason"], 0) + 1
    curve = journal.equity_curve(mode)
    peak, mdd = 0.0, 0.0
    for e in curve:
        peak = max(peak, e)
        if peak > 0:
            mdd = max(mdd, (peak - e) / peak)
    return Stats(
        trades=n,
        wins=len(wins),
        losses=len(losses),
        win_rate=len(wins) / n if n else 0.0,
        avg_win=gross_win / len(wins) if wins else 0.0,
        avg_loss=-gross_loss / len(losses) if losses else 0.0,
        expectancy=sum(pnls) / n if n else 0.0,
        profit_factor=gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0),
        total_pnl=round(sum(pnls), 2),
        max_drawdown_pct=mdd,
        by_exit=by_exit,
    )


def gate(s: Stats) -> list[tuple[str, bool, str]]:
    return [
        ("enough trades", s.trades >= GATE["min_trades"], f"{s.trades} / {GATE['min_trades']}"),
        ("positive expectancy", s.expectancy > GATE["min_expectancy"], f"${s.expectancy:.2f} per trade"),
        ("profit factor", s.profit_factor >= GATE["min_profit_factor"],
         f"{s.profit_factor:.2f} (need {GATE['min_profit_factor']})"),
        ("max drawdown", s.max_drawdown_pct <= GATE["max_drawdown_pct"],
         f"{s.max_drawdown_pct:.1%} (max {GATE['max_drawdown_pct']:.0%})"),
    ]


def format_stats(label: str, s: Stats) -> str:
    return "\n".join([
        f"== {label} ==",
        f"trades {s.trades}  wins {s.wins}  losses {s.losses}  win rate {s.win_rate:.1%}",
        f"avg win ${s.avg_win:.2f}  avg loss ${s.avg_loss:.2f}  expectancy ${s.expectancy:.2f}/trade",
        f"profit factor {s.profit_factor:.2f}  total P&L ${s.total_pnl:.2f}  max drawdown {s.max_drawdown_pct:.1%}",
        f"exits by reason: {s.by_exit or '-'}",
    ])
