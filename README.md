# rh-agent

![tests](https://github.com/DavidAlassaf110/rh-agent/actions/workflows/ci.yml/badge.svg)

A command-line trading agent for [Robinhood Agentic Trading](https://robinhood.com/us/en/newsroom/robinhood-is-now-open-to-agents/)
where an AI reviews trade ideas but **can never place an order itself**. Every order has to pass
a risk engine written in plain, tested Python first. Built as my solo capstone for IS 4010.

## What it does

Retail traders tend to judge a strategy by its *win rate*, and that number is easy to game: a
strategy can win most of the time and still lose money if its losses are bigger than its wins.
rh-agent is built around the number that actually matters, **expectancy** (average profit per
trade), and around not trusting a strategy until there's enough evidence for it.

It does three things:

1. **Backtests** a simple strategy (buy sharp dips in stocks that are still in a long-term
   uptrend) on daily prices from any CSV file, including Yahoo Finance downloads.
2. **Simulates the whole agent offline** (`demo`): code finds candidates, a reviewer approves
   or rejects them, a risk engine checks every order, and a journal records everything. Trades
   the reviewer *rejected* are paper-traded as well, so you can see whether the reviewer actually helps.
3. **Runs against a real Robinhood account** in shadow mode (paper trades on live prices) and,
   only after two separate switches are turned on, live mode. Claude reviews each candidate
   against recent SEC filings and earnings dates.

Parts 1 and 2 need no account, no API key and no internet connection. Part 3 is optional; see
[GAMEPLAN.md](GAMEPLAN.md).

> Not financial advice. The sample data is synthetic, and nothing here shows the strategy
> makes money. In the examples below it mostly doesn't.

## Installation

You need **Python 3.11 or newer** and git.

```bash
git clone https://github.com/DavidAlassaf110/rh-agent.git
cd rh-agent

python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -e ".[dev]"          # installs the `rh-agent` command and pytest
```

Check that it worked:

```bash
pytest -q                        # should end with "63 passed"
rh-agent --help
```

## Usage

```
rh-agent <command> [options]
```

| Command | Needs an account? | What it does |
|---|---|---|
| `backtest FILE.csv [...]` | No | Test the strategy on daily prices. `--trades` lists every trade, `--equity`, `--slippage-bps` |
| `demo` | No | Simulate the full agent on a made-up market. `--days`, `--seed`, `--equity`, `--quiet` |
| `report [--db FILE]` | No | Win rate, expectancy, profit factor, drawdown and the go-live checklist from a journal |
| `status` | No | Mode, kill switch, open positions and orders |
| `kill [reason]` / `resume` | No | Halt / un-halt all trading |
| `auth` | Yes | One-time Robinhood login in your browser |
| `tools [--dump FILE]`, `accounts`, `probe [SYMBOL]` | Yes | Inspect and verify the Robinhood connection |
| `run-once [--force]` / `loop` | Yes | One agent cycle / run every 15 minutes |

Run every command from the repository folder, since that's where `config/` lives. Results are
saved in `data/`, which git ignores.

## Examples

### 1. Backtest a price file, listing every trade

```
$ rh-agent backtest sample_data/DEMO_UPTREND.csv --trades
strategy rsi-dip-uptrend-v0: buy when RSI(14) < 32 above the 200-day average; stop 5%, target 8%, max hold 10 days; risk 1%/trade

== DEMO_UPTREND: 2023-10-23 to 2025-11-24 (546 trading days) ==
trades 4  wins 2  losses 2  win rate 50.0%
avg win $6.33  avg loss $-5.83  expectancy $0.25/trade
profit factor 1.09  max drawdown 1.3%
equity $1,000.00 -> $1,001.01 (+0.1%)  buy & hold +53.7%
entry       exit           qty        in       out       P&L  reason
2024-02-21  2024-02-23       2     98.67     93.45    -10.43  stop
2024-02-23  2024-03-08       2     93.55     96.91     +6.73  time
2024-12-25  2025-01-08       1    119.60    118.38     -1.22  time
2025-07-30  2025-08-13       1    127.28    133.21     +5.93  time

Note: 4 trade(s) is too few to judge a strategy (GAMEPLAN.md asks for 30+).
```

The first 210 rows are used to compute the 200-day average, so trading starts later than the
file does. Each trade risks 1% of the account and uses at most 20% of it, which is why the
result is so much smaller than buy-and-hold.

### 2. Several files at once, a Yahoo Finance export, and higher trading costs

```
$ rh-agent backtest sample_data/DEMO_ROLLOVER.csv sample_data/DEMO_YAHOO.csv --slippage-bps 10
strategy rsi-dip-uptrend-v0: buy when RSI(14) < 32 above the 200-day average; stop 5%, target 8%, max hold 10 days; risk 1%/trade

== DEMO_ROLLOVER: 2023-10-23 to 2025-11-24 (546 trading days) ==
trades 2  wins 0  losses 2  win rate 0.0%
avg win $0.00  avg loss $-7.04  expectancy $-7.04/trade
profit factor 0.00  max drawdown 1.4%
equity $1,000.00 -> $985.93 (-1.4%)  buy & hold -26.2%

== DEMO_YAHOO: 2024-10-21 to 2025-12-04 (293 trading days) ==
trades 3  wins 0  losses 3  win rate 0.0%
avg win $0.00  avg loss $-4.83  expectancy $-4.83/trade
profit factor 0.00  max drawdown 1.5%
equity $1,000.00 -> $985.50 (-1.5%)  buy & hold +21.9%

Note: 5 trade(s) is too few to judge a strategy (GAMEPLAN.md asks for 30+).
```

`DEMO_YAHOO.csv` uses Yahoo's column layout (`Date,Open,High,Low,Close,Adj Close,Volume`) and has
a row of `null`s; the loader uses `Adj Close` and skips the null row. To test a real stock,
download its daily history from Yahoo Finance as CSV and pass that file instead.

### 3. Simulate the whole agent

```
$ rh-agent demo --quiet
Simulated market: 8 made-up tickers, seed 42, 120 trading days, $10,000 paper account.
Prices are random, not real. Reviewer: offline rules standing in for Claude (no API key needed).

Ran 120 trading days (2026-01-05 to 2026-06-19).
Reviewer decisions (one per symbol per day): 7 approved, 3 approved at reduced size, 9 rejected
Still open at the end (not counted below): ALFA, CHRL

== shadow ==
trades 8  wins 4  losses 4  win rate 50.0%
avg win $21.40  avg loss $-68.51  expectancy $-23.55/trade
profit factor 0.31  total P&L $-188.43  max drawdown 2.5%
exits by reason: {'time': 5, 'stop': 3}

Go-live gate (GAMEPLAN.md, Phase 3):
  [ ] enough trades: 8 / 30
  [ ] positive expectancy: $-23.55 per trade
  [ ] profit factor: 0.31 (need 1.2)
  [x] max drawdown: 2.5% (max 10%)

== counterfactual ==
trades 2  wins 1  losses 1  win rate 50.0%
avg win $102.62  avg loss $-96.59  expectancy $3.02/trade
profit factor 1.06  total P&L $6.03  max drawdown 1.2%
exits by reason: {'stop': 1, 'time': 1}

counterfactual = trades the reviewer rejected, paper-traded anyway. If these do as well
as 'shadow', the reviewer isn't adding value: change its prompt or turn it off.

Journal saved to data/demo/demo.db. See it again with: rh-agent report --db data/demo/demo.db
```

This is the win-rate trap in one screen: a 50% win rate, but the average loss is three times
the average win, so the strategy loses money. Without `--quiet`, each fill is printed as it
happens (`2026-01-15  BOUGHT 10 ALFA @ 181.96`). A different `--seed` gives a different market;
the same seed always gives the same result.

### 4. Bad input gets a one-line explanation, not a traceback

```
$ rh-agent backtest missing.csv
error: file not found: missing.csv

$ rh-agent backtest typo.csv
error: typo.csv line 3: close '1O2.25' is not a number

$ rh-agent demo --days zero
rh-agent demo: error: argument --days: 'zero' is not a whole number

$ rh-agent status          # after adding `max_positons: 3` to config/risk.yaml
error: risk.yaml has 1 problem(s):
  max_positons: unknown setting (typo?)

$ rh-agent run-once
error: ANTHROPIC_API_KEY is not set (add it to .env), or set llm.enabled: false in config/strategy.yaml to run without the reviewer.
```

A misspelled risk setting is an error on purpose. If it were silently ignored, a limit you
think is on would actually be off.

### 5. Kill switch

```
$ rh-agent kill "testing the switch"
Kill switch ON. The agent will not trade until `rh-agent resume`.

$ rh-agent status
mode: shadow (live allowed: False)
kill switch: ON - testing the switch
robinhood token: missing (run rh-agent auth)
...

$ rh-agent resume
Kill switch OFF.
```

The switch also trips by itself when the account falls 15% from its peak or after 3 failed
cycles in a row.

## How it works

```mermaid
flowchart TD
    S[Scheduler: every 15 min] --> O[Orchestrator]
    M[(Market data: Robinhood, or the simulator in demo)] --> O
    O -->|code finds candidates| L[Reviewer: Claude, or offline rules in demo]
    L -->|approve / reject / shrink| R{Risk engine: hard limits in plain code}
    R -->|fail| X[Blocked + logged]
    R -->|pass| B["Broker: shadow paper fills, or live review then place order"]
    B --> J[(Journal + alerts)]
    X --> J
```

Each cycle: kill switch → prices → record fills → drawdown check → exits (stop, target, 10-day
time limit) → entries (candidates → reviewer → position size → risk engine → broker) → journal.

Safety rules the code enforces:

- **The reviewer can't place orders.** It can only approve, reject, or shrink a candidate code
  already found. If the API call fails, every candidate is rejected (fail closed).
- **The risk engine is plain code** (`risk.py`): limit orders only, no short selling, 1% max
  risk per trade, position and daily-loss caps, spread and price sanity checks, no new trades
  just before earnings. Anything missing or odd is a rejection.
- **Only two write actions exist** (`place_equity_order`, `cancel_equity_order`), and only the live
  broker may use them.
- **Live trading needs two locks:** `mode: live` in `config/risk.yaml` *and*
  `RH_AGENT_ALLOW_LIVE=yes` in `.env`.

## Configuration

| File | What's in it |
|---|---|
| `config/risk.yaml` | Hard limits: risk per trade, position size, daily loss, drawdown, trading window |
| `config/strategy.yaml` | Watchlist, signal settings (RSI period and threshold, trend length), exits, reviewer model |
| `.env` (copy `.env.example`) | API key, Robinhood account number, alert webhook, live lock. Never committed |

Both YAML files are validated on load: unknown settings, impossible values (like
`max_positions: 0`) and broken YAML are reported with the file and setting name.

## Running the tests

```bash
pytest -q          # 63 tests, about 3 seconds
pytest -v          # see each test name
```

The tests cover the risk engine's rules, position sizing, the signal math, CSV parsing and every
CSV error, the backtest on small price series worked out by hand (the expected numbers are
explained in the test comments), full shadow trading cycles, the kill switch, the demo, config
validation, and the CLI's error messages. GitHub Actions runs them on Python 3.11 to 3.13 on
every push to `main`, then smoke-tests `backtest`, `demo` and `status`.

## Project layout

```
config/              risk.yaml (hard limits), strategy.yaml (signal, exits, watchlist)
sample_data/         synthetic price CSVs for trying the backtest
scripts/             make_sample_data.py, which regenerates sample_data/
src/rh_agent/
  cli.py             command line and error handling
  backtest.py        CSV loading and the daily backtest
  simulate.py        simulated market + offline reviewer for `demo`
  orchestrator.py    one cycle of the agent loop
  risk.py            risk engine and position sizing (pure functions)
  signals.py         RSI and moving-average signal (pure functions)
  llm.py             Claude reviewer (approve / reject / shrink only)
  brokers.py         ShadowBroker (paper fills) and LiveBroker (real orders)
  journal.py         SQLite record of every decision, order and trade
  report.py          stats and the go-live checklist
  market.py          Robinhood tool calls and response parsing
  robinhood.py       MCP connection, login, write-tool allowlist
  filings.py         recent SEC filings as context for the reviewer
  safety.py          kill switch and webhook alerts
  config.py          config loading and validation
  models.py          shared data types
tests/               63 pytest tests
deploy/              systemd unit for running `loop` on an always-on machine
GAMEPLAN.md          step-by-step plan for going from shadow to live
AGENTS.md            orientation for AI assistants and new contributors
AI_USAGE.md          how AI was used to build this
```

## Known limitations

- **The Robinhood connection is untested against the real service.** Robinhood publishes its tool
  names but not their exact inputs and outputs, and the development environment couldn't
  reach Robinhood. The argument and field names in `market.py` are best guesses until someone
  runs `rh-agent probe` with a real account (GAMEPLAN.md, Phase 1). The offline commands don't
  depend on this.
- **Backtests use daily closes only.** A stop that would have triggered during the day is only
  noticed at the close, and a price gap can exit well past the stop.
- **Stops are checked every 15 minutes, not held at the broker,** so a fast drop between checks
  can lose more than the planned 1%.
- **Small accounts can't buy many stocks.** At 1% risk, a $1,000 account sizes to 0 shares of a
  $300 stock, so those signals are skipped. `fractional_shares: true` helps if Robinhood
  accepts fractional limit orders.
- **The reviewer can't be backtested.** Claude may already know how past dates turned out, which
  would make results look better than they could be live. The demo uses fixed rules instead.
- **The sample data is synthetic,** and its dates include market holidays.
- **No market-holiday calendar** for live runs.

## Future ideas

- Resting stop orders at Robinhood, if supported
- A news feed for the reviewer alongside SEC filings
- Backtests over many symbols at once with a shared account
- An HTML report with an equity curve
- Options and crypto, only after stocks have a track record

## Disclaimer

Educational project. Not financial advice. Trading involves risk of loss, and you're
responsible for any trades the agent places in your account.
