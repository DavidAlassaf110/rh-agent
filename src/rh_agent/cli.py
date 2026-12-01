"""Command line entry point: `rh-agent <command>`."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .backtest import format_result, load_csv, run_backtest
from .brokers import LiveBroker, ShadowBroker
from .filings import recent_filings
from .journal import Journal
from .llm import ApproveAllReviewer, ClaudeReviewer
from .market import TOOL_ARGS, RobinhoodMarket
from .orchestrator import Deps, run_cycle
from .report import format_stats, gate, stats
from .robinhood import RobinhoodMCP
from .safety import Alerts, KillSwitch


def _paths():
    d = config.data_dir()
    return d, d / "rh_oauth.json", d / "journal.db"


async def cmd_auth(_args) -> None:
    _, token, _ = _paths()
    async with RobinhoodMCP(token, interactive=True) as rh:
        tools = await rh.list_tools()
    print(f"Authorized. Token saved to {token}. Server exposes {len(tools)} tools.")


async def cmd_tools(args) -> None:
    _, token, _ = _paths()
    async with RobinhoodMCP(token) as rh:
        tools = await rh.list_tools()
    if args.dump:
        Path(args.dump).write_text(json.dumps(tools, indent=2, default=str))
        print(f"Wrote {len(tools)} tool schemas to {args.dump}")
    for t in tools:
        print(f"- {t['name']}: {(t['description'] or '').splitlines()[0] if t['description'] else ''}")


async def cmd_accounts(_args) -> None:
    _, token, _ = _paths()
    async with RobinhoodMCP(token) as rh:
        print(json.dumps(await rh.call("get_accounts", {}), indent=2, default=str))
    print("\nPut your agentic account number in .env as RH_AGENTIC_ACCOUNT=...")


async def cmd_probe(args) -> None:
    """Print raw responses for every read tool the adapter depends on."""
    _, token, _ = _paths()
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
    data, token, db = _paths()
    journal = Journal(db)
    kill = KillSwitch(data)
    alerts = Alerts()
    reviewer = ClaudeReviewer(strategy.llm) if strategy.llm.enabled else ApproveAllReviewer()

    if limits.mode == "live" and not config.live_allowed(limits):
        sys.exit("risk.yaml says mode: live but RH_AGENT_ALLOW_LIVE is not 'yes'. Refusing to start.")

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


def cmd_report(_args) -> None:
    _, _, db = _paths()
    j = Journal(db)
    limits = config.load_limits()
    modes = ["live"] if limits.mode == "live" else ["shadow", "counterfactual"]
    for mode in modes:
        s = stats(j, mode)
        print(format_stats(mode, s))
        if mode == "shadow":
            print("\nGo-live gate (GAMEPLAN.md, Phase 3):")
            for name, ok, detail in gate(s):
                print(f"  [{'x' if ok else ' '}] {name}: {detail}")
        print()
    if "counterfactual" in modes:
        print("counterfactual = trades the LLM rejected, paper-traded anyway. If these do as well as\n"
              "'shadow', the LLM isn't adding value and you should drop it or change its prompt.")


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
    sub.add_parser("report", help="performance stats and go-live gate")
    b = sub.add_parser("backtest", help="offline backtest of the signal on daily prices from CSV files")
    b.add_argument("files", nargs="+", help="CSV with date and close columns (Yahoo Finance exports work)")
    b.add_argument("--equity", type=float, default=1000.0, help="starting equity (default 1000)")
    b.add_argument("--slippage-bps", type=float, default=5.0,
                   help="cost per fill in basis points, against you (default 5)")
    b.add_argument("--trades", action="store_true", help="list every trade")
    k = sub.add_parser("kill", help="halt all trading")
    k.add_argument("reason", nargs="?")
    sub.add_parser("resume", help="clear the kill switch")
    sub.add_parser("status", help="mode, kill switch, positions, open orders")
    args = ap.parse_args(argv)

    sync_cmds = {"report": cmd_report, "backtest": cmd_backtest, "kill": cmd_kill, "resume": cmd_resume, "status": cmd_status}
    async_cmds = {"auth": cmd_auth, "tools": cmd_tools, "accounts": cmd_accounts, "probe": cmd_probe,
                  "run-once": cmd_run_once, "loop": cmd_loop}
    if args.cmd in sync_cmds:
        sync_cmds[args.cmd](args)
        return
    try:
        asyncio.run(async_cmds[args.cmd](args))
    except KeyboardInterrupt:
        print("stopped")
    except BaseException as e:  # MCP/anyio errors arrive wrapped in exception groups
        if isinstance(e, SystemExit):
            raise
        sys.exit(f"rh-agent {args.cmd} failed: {_root_cause(e)}")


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
