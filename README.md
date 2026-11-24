# rh-agent

A risk-gated LLM trading agent for [Robinhood Agentic Trading](https://robinhood.com/us/en/newsroom/robinhood-is-now-open-to-agents/).
It runs in **shadow mode by default**: it watches live prices and paper-trades, and it only
places real orders after you flip two separate switches.

**Start with [GAMEPLAN.md](GAMEPLAN.md).** It's the step-by-step plan from setup to live trading,
with the gates each phase has to pass.

## How it works

```mermaid
flowchart TD
    S[Scheduler: every 15 min] --> O[Orchestrator]
    RH[(Robinhood MCP: quotes, bars, earnings, positions)] --> O
    SEC[(SEC EDGAR filings)] --> O
    O -->|code finds candidates| L[Claude: approve / reject / shrink]
    L --> R{Risk engine: hard limits in plain code}
    R -->|fail| X[Blocked + logged]
    R -->|pass| B["Broker: shadow paper fills, or live review then place order"]
    B --> J[(Journal + alerts)]
    X --> J
```

Each cycle: kill switch check → quotes → sync fills → drawdown check → **exits** (stop,
target, time) → **entries**: code-generated candidates → LLM review → position sizing → risk
engine → broker → journal.

### Safety model

- **The LLM can't place orders.** It only returns approve/reject plus an optional size
  reduction. It can't add symbols, raise size or move stops. If the API call fails, every
  candidate is rejected.
- **The risk engine is plain code** (`src/rh_agent/risk.py`). It checks limit-only orders,
  no shorting, per-trade risk, position size, max positions, orders per day, daily loss,
  spread, fat-finger price, an earnings blackout and reward/risk. It fails closed.
- **Write tools are allowlisted.** The MCP client refuses every write tool except
  `place_equity_order` and `cancel_equity_order`, and only `LiveBroker` may call those.
- **Two locks for live trading:** `mode: live` in `config/risk.yaml` *and*
  `RH_AGENT_ALLOW_LIVE=yes` in `.env`.
- **Kill switch:** `rh-agent kill`. It trips automatically on the drawdown limit or on 3 failed
  cycles in a row.
- **Ring-fenced account:** Robinhood's agentic account only holds the money you deposit into it.
- **Counterfactual tracking:** in shadow mode, trades the LLM rejected are paper-traded too, so
  you can measure whether the LLM is actually helping.

## Quickstart

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # add ANTHROPIC_API_KEY and SEC_USER_AGENT
pytest -q

rh-agent auth                 # one-time Robinhood OAuth in your browser
rh-agent tools --dump tool_schemas.json
rh-agent accounts             # put the agentic account number in .env
rh-agent probe AAPL           # check market.py parses real responses (GAMEPLAN Phase 1)
rh-agent run-once --force     # one full cycle, shadow mode
rh-agent loop                 # run continuously
```

## Commands

| Command | What it does |
|---|---|
| `rh-agent auth` | Authorize with Robinhood (browser, once) |
| `rh-agent tools [--dump FILE]` | List the MCP server's tools / save their schemas |
| `rh-agent accounts` | Show your accounts so you can set `RH_AGENTIC_ACCOUNT` |
| `rh-agent probe [SYMBOL]` | Raw responses plus what `market.py` parsed from them |
| `rh-agent run-once [--force]` | One cycle (`--force` runs even when the market is closed) |
| `rh-agent loop` | Cycles forever on the schedule in `strategy.yaml` |
| `rh-agent report` | Win rate, expectancy, profit factor, drawdown, go-live gate |
| `rh-agent status` | Mode, kill switch, token, positions, open orders |
| `rh-agent kill [reason]` / `resume` | Halt / un-halt all trading |

## Configuration

- `config/risk.yaml`: hard limits. The LLM never sees this file.
- `config/strategy.yaml`: universe, signal settings, exits, model, schedule.
- `.env`: API keys, account number, alert webhook, live lock.

The default strategy buys oversold dips (RSI below 32) in large caps still above their 200-day
average, with a 5% stop, an 8% target and a 10-day time stop. It's a starting point for
testing the pipeline, not a recommendation.

## Project layout

```
config/            risk.yaml, strategy.yaml
src/rh_agent/
  cli.py           command line
  orchestrator.py  one cycle of the loop
  risk.py          risk engine + position sizing (pure functions)
  signals.py       deterministic candidate generation
  llm.py           Claude reviewer (approve / reject / shrink only)
  market.py        Robinhood tool arguments + response parsing (verify in Phase 1)
  robinhood.py     MCP client, OAuth, write-tool allowlist
  brokers.py       ShadowBroker (paper) and LiveBroker (real orders)
  journal.py       SQLite record of everything
  report.py        stats + go-live gate
  filings.py       SEC EDGAR context for the LLM
  safety.py        kill switch + webhook alerts
tests/             risk, signals, parsing, and end-to-end shadow cycles
deploy/            systemd unit for an always-on box
```

## Put it on GitHub

Keep the repo **private**. `.env`, `data/` and the OAuth token are gitignored.

```bash
# with the GitHub CLI
gh repo create rh-agent --private --source=. --push

# or create an empty private repo on github.com first, then
git remote add origin git@github.com:YOUR_USERNAME/rh-agent.git
git push -u origin main
```

GitHub Actions runs the tests on every push (`.github/workflows/ci.yml`). Don't run the
trading loop itself on GitHub Actions: scheduled runs there can start late, and the journal
would need somewhere persistent to live. Use an always-on machine instead (`deploy/`).

## Disclaimer

For education and personal use. Not financial advice. Trading involves risk of loss.
You're responsible for every trade the agent places in your account.
