"""SQLite journal: every cycle, candidate, LLM decision, risk verdict, order, fill and trade.

This is the evidence you use to decide whether to go live (see GAMEPLAN.md), and the
input for the trade autopsy later.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .models import Candidate, Decision, Position, Proposal, Verdict

SCHEMA = """
CREATE TABLE IF NOT EXISTS cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, mode TEXT, status TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS candidates (
    cycle_id INTEGER, symbol TEXT, data TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
    cycle_id INTEGER, symbol TEXT, action TEXT, size_factor REAL, rationale TEXT
);
CREATE TABLE IF NOT EXISTS verdicts (
    cycle_id INTEGER, ts TEXT, mode TEXT, symbol TEXT, side TEXT, intent TEXT,
    approved INTEGER, reasons TEXT, proposal TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, cycle_id INTEGER, ts TEXT, mode TEXT,
    symbol TEXT, side TEXT, intent TEXT, quantity REAL, limit_price REAL,
    stop_price REAL, target_price REAL, status TEXT, broker_order_id TEXT,
    filled_price REAL, filled_ts TEXT, exit_reason TEXT, thesis TEXT
);
CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT, mode TEXT, quantity REAL, avg_cost REAL, stop REAL, target REAL,
    opened_ts TEXT, PRIMARY KEY (symbol, mode)
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT, symbol TEXT, quantity REAL,
    entry_price REAL, exit_price REAL, entry_ts TEXT, exit_ts TEXT, pnl REAL, exit_reason TEXT
);
CREATE TABLE IF NOT EXISTS equity (
    ts TEXT, mode TEXT, equity REAL
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Journal:
    def __init__(self, path: Path | str, fast: bool = False):
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        if fast:  # simulations: skip fsync on every write (a crash loses the run, which is fine there)
            self.db.execute("PRAGMA synchronous=OFF")
            self.db.execute("PRAGMA journal_mode=MEMORY")
        self.db.executescript(SCHEMA)
        self.db.commit()

    # ---- cycles -------------------------------------------------------------
    def start_cycle(self, mode: str, now: datetime) -> int:
        cur = self.db.execute(
            "INSERT INTO cycles (ts, mode, status) VALUES (?, ?, 'running')", (now.isoformat(), mode)
        )
        self.db.commit()
        return int(cur.lastrowid)

    def end_cycle(self, cycle_id: int, status: str, note: str = "") -> None:
        self.db.execute("UPDATE cycles SET status=?, note=? WHERE id=?", (status, note, cycle_id))
        self.db.commit()

    def consecutive_errors(self) -> int:
        rows = self.db.execute("SELECT status FROM cycles ORDER BY id DESC LIMIT 20").fetchall()
        n = 0
        for r in rows:
            if r["status"] != "error":
                break
            n += 1
        return n

    # ---- decisions ------------------------------------------------------------
    def log_candidate(self, cycle_id: int, c: Candidate) -> None:
        self.db.execute("INSERT INTO candidates VALUES (?, ?, ?)", (cycle_id, c.symbol, c.model_dump_json()))
        self.db.commit()

    def log_decision(self, cycle_id: int, d: Decision) -> None:
        self.db.execute(
            "INSERT INTO decisions VALUES (?, ?, ?, ?, ?)", (cycle_id, d.symbol, d.action, d.size_factor, d.rationale)
        )
        self.db.commit()

    def decision_on(self, symbol: str, day: str) -> Decision | None:
        """The latest reviewer decision for `symbol` on UTC date `day`, if any. Fail-closed
        rejections (API errors) are ignored so a transient outage doesn't block the whole day."""
        row = self.db.execute(
            """SELECT d.* FROM decisions d JOIN cycles c ON c.id = d.cycle_id
               WHERE d.symbol=? AND substr(c.ts,1,10)=? AND d.rationale NOT LIKE '[fail-closed]%'
               ORDER BY c.id DESC LIMIT 1""",
            (symbol, day),
        ).fetchone()
        if row is None:
            return None
        return Decision(symbol=row["symbol"], action=row["action"], size_factor=row["size_factor"],
                        rationale=row["rationale"])

    def log_verdict(self, cycle_id: int, mode: str, p: Proposal, v: Verdict, now: datetime) -> None:
        self.db.execute(
            "INSERT INTO verdicts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (cycle_id, now.isoformat(), mode, p.symbol, p.side, p.intent, int(v.approved), json.dumps(v.reasons),
             p.model_dump_json()),
        )
        self.db.commit()

    # ---- orders ---------------------------------------------------------------
    def record_order(self, cycle_id: int, mode: str, p: Proposal, status: str, now: datetime,
                     broker_order_id: str | None = None) -> int:
        cur = self.db.execute(
            """INSERT INTO orders (cycle_id, ts, mode, symbol, side, intent, quantity, limit_price,
               stop_price, target_price, status, broker_order_id, exit_reason, thesis)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_id, now.isoformat(), mode, p.symbol, p.side, p.intent, p.quantity, p.limit_price,
             p.stop_price, p.target_price, status, broker_order_id, p.exit_reason, p.thesis),
        )
        self.db.commit()
        return int(cur.lastrowid)

    def open_orders(self, mode: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM orders WHERE mode=? AND status IN ('pending','submitted') ORDER BY id", (mode,)
        ).fetchall()

    def set_order_status(self, order_id: int, status: str, filled_price: float | None = None,
                         filled_ts: datetime | None = None) -> None:
        self.db.execute(
            "UPDATE orders SET status=?, filled_price=COALESCE(?, filled_price), filled_ts=COALESCE(?, filled_ts) WHERE id=?",
            (status, filled_price, filled_ts.isoformat() if filled_ts else None, order_id),
        )
        self.db.commit()

    def orders_today(self, mode: str, now: datetime) -> int:
        day = now.astimezone(timezone.utc).date().isoformat()
        row = self.db.execute(
            "SELECT COUNT(*) AS n FROM orders WHERE mode=? AND substr(ts,1,10)=? AND status!='blocked'", (mode, day)
        ).fetchone()
        return int(row["n"])

    # ---- positions & trades ----------------------------------------------------
    def positions(self, mode: str) -> dict[str, Position]:
        rows = self.db.execute("SELECT * FROM positions WHERE mode=?", (mode,)).fetchall()
        return {
            r["symbol"]: Position(
                symbol=r["symbol"], quantity=r["quantity"], avg_cost=r["avg_cost"], stop=r["stop"],
                target=r["target"], opened_at=datetime.fromisoformat(r["opened_ts"]) if r["opened_ts"] else None,
            )
            for r in rows
        }

    def upsert_position(self, mode: str, pos: Position) -> None:
        self.db.execute(
            """INSERT INTO positions VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(symbol, mode) DO UPDATE SET quantity=excluded.quantity, avg_cost=excluded.avg_cost,
               stop=excluded.stop, target=excluded.target, opened_ts=COALESCE(positions.opened_ts, excluded.opened_ts)""",
            (pos.symbol, mode, pos.quantity, pos.avg_cost, pos.stop, pos.target,
             pos.opened_at.isoformat() if pos.opened_at else None),
        )
        self.db.commit()

    def remove_position(self, mode: str, symbol: str) -> None:
        self.db.execute("DELETE FROM positions WHERE mode=? AND symbol=?", (mode, symbol))
        self.db.commit()

    def record_trade(self, mode: str, symbol: str, qty: float, entry: float, exit_price: float,
                     entry_ts: datetime | None, exit_ts: datetime, reason: str) -> float:
        pnl = round((exit_price - entry) * qty, 2)
        self.db.execute(
            "INSERT INTO trades (mode, symbol, quantity, entry_price, exit_price, entry_ts, exit_ts, pnl, exit_reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mode, symbol, qty, entry, exit_price, entry_ts.isoformat() if entry_ts else None,
             exit_ts.isoformat(), pnl, reason),
        )
        self.db.commit()
        return pnl

    def trades(self, mode: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM trades WHERE mode=? ORDER BY id", (mode,)).fetchall()

    def realized_pnl(self, mode: str, since_day: str | None = None) -> float:
        q = "SELECT COALESCE(SUM(pnl),0) AS s FROM trades WHERE mode=?"
        args: tuple = (mode,)
        if since_day:
            q += " AND substr(exit_ts,1,10)>=?"
            args = (mode, since_day)
        return float(self.db.execute(q, args).fetchone()["s"])

    # ---- equity curve ------------------------------------------------------------
    def record_equity(self, mode: str, equity: float, now: datetime) -> None:
        self.db.execute("INSERT INTO equity VALUES (?, ?, ?)", (now.isoformat(), mode, equity))
        self.db.commit()

    def high_water_mark(self, mode: str) -> float | None:
        row = self.db.execute("SELECT MAX(equity) AS m FROM equity WHERE mode=?", (mode,)).fetchone()
        return row["m"]

    def equity_curve(self, mode: str) -> list[float]:
        return [r["equity"] for r in self.db.execute("SELECT equity FROM equity WHERE mode=? ORDER BY ts", (mode,))]
