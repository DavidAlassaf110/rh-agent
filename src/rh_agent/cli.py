"""Command line entry point: `rh-agent <command>`."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .config import ConfigError
from .backtest import DataError, format_result, load_csv, run_backtest
from .brokers import LiveBroker, ShadowBroker
from .filings import recent_filings
from .journal import Journal
from .llm import ApproveAllReviewer, ClaudeReviewer
from .market import TOOL_ARGS, RobinhoodMarket
from .orchestrator import Deps, run_cycle
from .report import format_stats, gate, stats
from .robinhood import RobinhoodMCP
from .safety import Alerts, KillSwitch
from .simulate import DEMO_SYMBOLS, run_demo


class UserError(Exception):
    """A problem the user can fix (missing file, bad option). Printed without a traceback."""


def _positive_int(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if n < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return n


def _non_negative_float(text: str) -> float:
    try:
        x = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not 0 <= x < float("inf"):
        raise argparse.ArgumentTypeError("can't be negative")
    return x


def _positive_float(text: str) -> float:
    try:
        x = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not x > 0 or x == float("inf"):
        raise argparse.ArgumentTypeError("must be a positive number")
    return x


def _paths():
    d = config.data_dir()
    return d, d / "rh_oauth.json", d / "journal.db"


def _require_token() -> Path:
    token = _paths()[1]
    if not token.exists():
        raise UserError("not connected to Robinhood yet: run `rh-agent auth` first. "
                        "(`rh-agent demo` and `rh-agent backtest` work without an account.)")
    return token


async def cmd_auth(_args) -> None:
    _, token, _ = _paths()
    async with RobinhoodMCP(token, interactive=True) as rh:
        tools = await rh.list_tools()
    print(f"Authorized. Token saved to {token}. Server exposes {len(tools)} tools.")


async def cmd_tools(args) -> None:
    token = _require_token()
    async with RobinhoodMCP(token) as rh:
        tools = await rh.list_tools()
    if args.dump:
        Path(args.dump).write_text(json.dumps(tools, indent=2, default=str))
        print(f"Wrote {len(tools)} tool schemas to {args.dump}")
    for t in tools:
        print(f"- {t['name']}: {(t['description'] or '').splitlines()[0] if t['description'] else ''}")


async def cmd_accounts(_args) -> None:
    token = _require_token()
    async with RobinhoodMCP(token) as rh:
        print(json.dumps(await rh.call("get_accounts", {}), indent=2, default=str))
    print("\nPut your agentic account number in .env as RH_AGENTIC_ACCOUNT=...")


async def cmd_probe(args) -> None:
    """Print raw responses for every read tool the adapter depends on."""
    token = _require_token()
    sym = args.symbol.upper()
    calls = {
        "get_equity_quotes": TOOL_ARGS["get_equity_quotes"]([sym]),
        "get_equity_historicals": TOOL_ARGS["get_equity_historicals"](sym),
        "get_earnings_results": TOOL_ARGS["get_earnings_results"](sym),
        "get_portfolio": TOOL_ARGS["get_portfolio"](),
        "get_equity_positions": TOOL_ARGS["get_equity_positions"](),
        "get_equity_orders": TOOL_ARGS["get_equity_orders"](),
    }
    async with RobinhoodMCP(token) as rh:
        for name, a in calls.items():
            print(f"\n### {name} {a}")
            try:
                out = json.dumps(await rh.call(name, a), indent=1, default=str)
                print(out[:3000] + ("\n... (truncated)" if len(out) > 3000 else ""))
            except Exception as e:
                print(f"ERROR: {e}")
        market = RobinhoodMarket(rh)
        print("\n### parsed by market.py")
        print("quotes:", await market.get_quotes([sym]))
        closes = await market.get_daily_closes(sym)
        print(f"daily closes: {len(closes)} bars, last 3 = {closes[-3:]}")
        print("earnings:", await market.get_earnings(sym, datetime.now().date()))


async def _run(args, once: bool) -> None:
    limits = config.load_limits()
    strategy = config.load_strategy()
    data, _, db = _paths()
    journal = Journal(db)
    kill = KillSwitch(data)
    alerts = Alerts()
    if limits.mode == "live" and not config.live_allowed(limits):
        raise UserError("risk.yaml says mode: live but RH_AGENT_ALLOW_LIVE is not 'yes'. Refusing to start.")
    if strategy.llm.enabled and not os.environ.get("ANTHROPIC_API_KEY"):
        raise UserError("ANTHROPIC_API_KEY is not set (add it to .env), or set llm.enabled: false in "
                        "config/strategy.yaml to run without the reviewer.")
    token = _require_token()
    reviewer = ClaudeReviewer(strategy.llm) if strategy.llm.enabled else ApproveAllReviewer()

    async with RobinhoodMCP(token) as rh:
        market = RobinhoodMarket(rh)
        if config.live_allowed(limits):
            broker = LiveBroker(journal, limits, market, strategy.exit.stop_pct)
            counterfactual = None
            print("*** LIVE MODE: real orders on the Robinhood agentic account ***")
        else:
            broker = ShadowBroker(journal, limits, "shadow")
            counterfactual = ShadowBroker(journal, limits, "counterfactual") if strategy.llm.enabled else None
        deps = Deps(market=market, broker=broker, reviewer=reviewer, journal=journal, limits=limits,
                    strategy=strategy, kill=kill, alerts=alerts, data_dir=data, counterfactual=counterfactual,
                    filings_fn=recent_filings)
        while True:
            rep = await run_cycle(deps, datetime.now(timezone.utc), force=getattr(args, "force", False))
            print(f"[{datetime.now():%Y-%m-%d %H:%M}] {rep.status} | candidates {len(rep.candidates)} | "
                  f"submitted {len(rep.submitted)} | blocked {len(rep.blocked)} | {'; '.join(rep.notes)}")
            for p, reasons in rep.blocked:
                print(f"   blocked {p.side} {p.symbol}: {'; '.join(reasons)}")
            for dcs in rep.decisions:
                print(f"   llm {dcs.action} {dcs.symbol} x{dcs.size_factor:.2f}: {dcs.rationale}")
            if once:
                return
            await asyncio.sleep(strategy.schedule.interval_minutes * 60)


async def cmd_run_once(args) -> None:
    await _run(args, once=True)


async def cmd_loop(args) -> None:
    await _run(args, once=False)


def cmd_report(args) -> None:
    db = Path(args.db) if args.db else _paths()[2]
    if not db.exists():
        raise UserError(f"no journal at {db}. Run `rh-agent demo` or `rh-agent run-once` first.")
    j = Journal(db)
    limits = config.load_limits()
    modes = ["live"] if (limits.mode == "live" and not args.db) else ["shadow", "counterfactual"]
    print_report(j, modes)


def print_report(j: Journal, modes: list[str]) -> None:
    for mode in modes:
        s = stats(j, mode)
        print(format_stats(mode, s))
        if mode == "shadow":
            print("\nGo-live gate (GAMEPLAN.md, Phase 3):")
            for name, ok, detail in gate(s):
                print(f"  [{'x' if ok else ' '}] {name}: {detail}")
        print()
    if "counterfactual" in modes:
        print("counterfactual = trades the reviewer rejected, paper-traded anyway. If these do as well\n"
              "as 'shadow', the reviewer isn't adding value: change its prompt or turn it off.")


def cmd_demo(args) -> None:
    limits = config.load_limits()
    strategy = config.load_strategy()
    workdir = config.data_dir() / "demo"
    print(f"Simulated market: {len(DEMO_SYMBOLS)} made-up tickers, seed {args.seed}, {args.days} trading days, "
          f"${args.equity:,.0f} paper account.")
    print("Prices are random, not real. Reviewer: offline rules standing in for Claude (no API key needed).\n")
    on_event = None if args.quiet else (lambda day, ev: print(f"{day}  {ev.removeprefix('[shadow] ')}"))
    r = asyncio.run(run_demo(args.days, args.seed, args.equity, workdir, limits, strategy, on_event))
    print(("" if args.quiet else "\n") + f"Ran {r.trading_days} trading days ({r.start} to {r.end}).")
    if r.halted:
        print(f"Stopped early: {r.halted}")
    print("Reviewer decisions (one per symbol per day): "
          + (", ".join(f"{v} {k}" for k, v in sorted(r.decisions.items())) or "none"))
    if r.open_positions:
        print(f"Still open at the end (not counted below): {', '.join(r.open_positions)}")
    print()
    print_report(Journal(r.db_path), ["shadow", "counterfactual"])
    shown = _display_path(r.db_path)
    print(f"\nJournal saved to {shown}. See it again with: rh-agent report --db {shown}")


def _display_path(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(p)


def cmd_backtest(args) -> None:
    strategy = config.load_strategy()
    limits = config.load_limits()
    results = []
    for f in args.files:
        for symbol, bars in load_csv(f).items():
            results.append(run_backtest(bars, symbol, strategy, limits, args.equity, args.slippage_bps))
    print(f"strategy {strategy.name}: buy when RSI({strategy.signal.rsi_period}) < "
          f"{strategy.signal.entry_rsi_below:g} above the {strategy.signal.trend_sma}-day average; "
          f"stop {strategy.exit.stop_pct:.0%}, target {strategy.exit.target_pct:.0%}, "
          f"max hold {strategy.exit.max_hold_days} days; risk {limits.risk_per_trade_pct:.0%}/trade\n")
    for r in results:
        print(format_result(r, show_trades=args.trades))
        print()
    total = sum(r.stats.trades for r in results)
    if total < 30:
        print(f"Note: {total} trade(s) is too few to judge a strategy (GAMEPLAN.md asks for 30+).")


def cmd_kill(args) -> None:
    KillSwitch(config.data_dir()).trip(args.reason or f"manual kill at {datetime.now():%Y-%m-%d %H:%M}")
    print("Kill switch ON. The agent will not trade until `rh-agent resume`.")


def cmd_resume(_args) -> None:
    KillSwitch(config.data_dir()).reset()
    print("Kill switch OFF.")


def cmd_status(_args) -> None:
    data, token, db = _paths()
    limits = config.load_limits()
    k = KillSwitch(data)
    print(f"mode: {limits.mode} (live allowed: {config.live_allowed(limits)})")
    print(f"kill switch: {'ON - ' + k.reason() if k.active() else 'off'}")
    print(f"robinhood token: {'present' if token.exists() else 'missing (run rh-agent auth)'}")
    if db.exists():
        j = Journal(db)
        mode = "live" if limits.mode == "live" else "shadow"
        print(f"open positions ({mode}): {list(j.positions(mode))}")
        print(f"open orders ({mode}): {[(o['side'], o['symbol']) for o in j.open_orders(mode)]}")


def main(argv: list[str] | None = None) -> None:
    config.load_env()
    ap = argparse.ArgumentParser(prog="rh-agent", description="Risk-gated LLM trading agent for Robinhood")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth", help="authorize with Robinhood (opens a browser)")
    t = sub.add_parser("tools", help="list the MCP server's tools")
    t.add_argument("--dump", help="write full tool schemas to this JSON file")
    sub.add_parser("accounts", help="show your accounts (find the agentic account number)")
    p = sub.add_parser("probe", help="print raw tool responses to verify market.py parsing")
    p.add_argument("symbol", nargs="?", default="AAPL")
    r = sub.add_parser("run-once", help="run a single cycle")
    r.add_argument("--force", action="store_true", help="run even if the market is closed")
    sub.add_parser("loop", help="run cycles forever on the strategy schedule")
    rp = sub.add_parser("report", help="performance stats and go-live gate")
    rp.add_argument("--db", help="journal file to read (default: data/journal.db)")
    dm = sub.add_parser("demo", help="offline simulation of the whole agent on a made-up market")
    dm.add_argument("--days", type=_positive_int, default=120, help="trading days to simulate (default 120)")
    dm.add_argument("--seed", type=int, default=42, help="random seed; same seed, same result (default 42)")
    dm.add_argument("--equity", type=_positive_float, default=10_000.0, help="paper account size (default 10000)")
    dm.add_argument("--quiet", action="store_true", help="only print the summary")
    b = sub.add_parser("backtest", help="offline backtest of the signal on daily prices from CSV files")
    b.add_argument("files", nargs="+", help="CSV with date and close columns (Yahoo Finance exports work)")
    b.add_argument("--equity", type=_positive_float, default=1000.0, help="starting equity (default 1000)")
    b.add_argument("--slippage-bps", type=_non_negative_float, default=5.0,
                   help="cost per fill in basis points, against you (default 5)")
    b.add_argument("--trades", action="store_true", help="list every trade")
    k = sub.add_parser("kill", help="halt all trading")
    k.add_argument("reason", nargs="?")
    sub.add_parser("resume", help="clear the kill switch")
    sub.add_parser("status", help="mode, kill switch, positions, open orders")
    args = ap.parse_args(argv)

    sync_cmds = {"report": cmd_report, "backtest": cmd_backtest, "demo": cmd_demo, "kill": cmd_kill, "resume": cmd_resume, "status": cmd_status}
    async_cmds = {"auth": cmd_auth, "tools": cmd_tools, "accounts": cmd_accounts, "probe": cmd_probe,
                  "run-once": cmd_run_once, "loop": cmd_loop}
    try:
        if args.cmd in sync_cmds:
            sync_cmds[args.cmd](args)
        else:
            asyncio.run(async_cmds[args.cmd](args))
    except (UserError, ConfigError, DataError) as e:
        sys.exit(f"error: {e}")
    except KeyboardInterrupt:
        print("stopped")
    except BrokenPipeError:  # output piped into `head` etc. and the reader closed early: not an error
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except BaseException as e:  # MCP/anyio errors arrive wrapped in exception groups
        if isinstance(e, SystemExit):
            raise
        root = _root_cause(e)
        sys.exit(f"rh-agent {args.cmd} failed: {root}")


def _root_cause(e: BaseException) -> str:
    """Dig through exception groups and chained causes for the most useful leaf error."""
    leaves: list[BaseException] = []

    def walk(x: BaseException) -> None:
        if isinstance(x, BaseExceptionGroup):
            for sub in x.exceptions:
                walk(sub)
        elif x.__cause__ is not None:
            walk(x.__cause__)
        else:
            leaves.append(x)

    walk(e)
    useful = [x for x in leaves if not isinstance(x, asyncio.CancelledError)] or leaves or [e]
    return f"{type(useful[0]).__name__}: {useful[0]}"


if __name__ == "__main__":
    main()
