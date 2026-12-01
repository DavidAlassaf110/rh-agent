# Game plan

Goal: find out, cheaply and safely, whether this agent has a real edge before it touches real
money, then scale only as fast as the evidence allows.

The principle behind every phase: **the agent earns each step with data from the journal.**
If a gate isn't met, you stay in the current phase or stop. You don't skip ahead.

| Phase | What happens | Money at risk | Typical length |
|---|---|---|---|
| 0. Setup | Accounts, keys, repo, offline demo | None | 1–2 days |
| 1. Verify the plumbing | Make `market.py` match Robinhood's real tool schemas | None | 2–4 days |
| 2. Shadow mode | Agent runs on live prices, paper trades only | None (API costs only) | 4–12 weeks |
| 3. Small live | Real orders, tiny account, same limits | Only what you deposit | 8+ weeks |
| 4. Scale or stop | Grow slowly, or shut it down | Grows in steps | Ongoing |

---

## Phase 0: Setup

- [ ] Confirm you have Robinhood Agentic Trading access (it is rolling out; Robinhood emails you).
- [ ] Open the dedicated agentic account in the Robinhood app. **Don't fund it yet.**
- [ ] Get a Claude API key at console.anthropic.com and set a monthly spend limit.
- [ ] Push this repo to GitHub (see README). Public is fine: `.env`, `data/` and the Robinhood
      token are gitignored, so double-check `git status` never shows them.
- [ ] On the machine that will run the agent: `python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"`
- [ ] `cp .env.example .env` and fill in `ANTHROPIC_API_KEY` and `SEC_USER_AGENT`.
- [ ] `pytest -q` passes.
- [ ] Try the offline commands to see the pipeline work end to end: `rh-agent demo` and
      `rh-agent backtest` on a real stock's daily history downloaded as CSV.

**Exit:** tests pass, `rh-agent status` runs.

## Phase 1: Verify the plumbing

Robinhood publishes tool names but not full argument and response formats, so the field names
in `src/rh_agent/market.py` are educated guesses. This phase replaces guesses with facts.

- [ ] `rh-agent auth` (opens a browser once; the token is cached in `data/`).
- [ ] `rh-agent tools --dump tool_schemas.json` and read the input schemas for
      `get_equity_quotes`, `get_equity_historicals`, `get_earnings_results`, `get_portfolio`,
      `get_equity_positions`, `get_equity_orders`, `review_equity_order`, `place_equity_order`,
      `cancel_equity_order`.
- [ ] `rh-agent accounts` and put the agentic account number in `.env` as `RH_AGENTIC_ACCOUNT`.
      Robinhood's reads span all your accounts, so this matters: the agent must size off the
      agentic account only.
- [ ] `rh-agent probe AAPL` and fix `TOOL_ARGS` and the `_parse_*` functions in `market.py`
      until the "parsed by market.py" section shows a correct quote, 210+ daily closes and the
      next earnings date.
- [ ] From the `place_equity_order` schema, note the allowed `order_type` and `time_in_force`
      values. If stop orders are supported, write that down (resting stops are a Phase 4 upgrade).
- [ ] Check whether limit orders accept fractional quantities. With 1% risk on a small account,
      most large caps size to 0 or 1 whole share, so many valid signals get skipped. If fractional
      limit orders work, set `fractional_shares: true` in `config/risk.yaml`.
- [ ] Save a scrubbed sample of each real response in `tests/fixtures/` and add parser tests.
- [ ] `rh-agent run-once --force` completes without errors (outside market hours it will log
      "outside entry window", which is expected).

**Exit:** probe output parses correctly, parser tests use real samples, a forced cycle runs clean.

## Phase 2: Shadow mode

The agent runs the full loop on live data. `ShadowBroker` paper-trades the approved trades
with conservative fills (buys at the ask, sells at the bid). `counterfactual` paper-trades the
candidates the LLM **rejected**, so you can tell whether the LLM helps.

Run it:
- [ ] On an always-on machine: `rh-agent loop` (or install `deploy/rh-agent.service`).
- [ ] Optional: set `ALERT_WEBHOOK_URL` for fills, blocked exits and errors.

Weekly routine (30 minutes):
- [ ] `rh-agent report`: win rate, average win and loss, expectancy, profit factor, drawdown.
- [ ] Read the LLM rationales for the week (`decisions` table). Are rejections specific, or vague?
- [ ] Compare `shadow` with `counterfactual`. If rejected trades do as well as approved ones,
      the LLM isn't adding value: change its prompt or turn it off (`llm.enabled: false`).
- [ ] Read every blocked verdict and error. Any wrong data goes back to Phase 1.

Rules that keep the results honest:
- Change strategy settings **at most every two weeks**, write each change in `CHANGELOG.md`, and
  start a fresh journal (`RH_AGENT_DATA=./data-v2`) when you do. Mixed settings make the stats meaningless.
- Thirty trades from 12 symbols can take months with a dip strategy. Widening the universe in
  shadow mode is a fine way to get a sample faster; it only costs API calls.
- Don't tune settings to make past shadow trades look better. That's overfitting, and it's
  the most common way a strategy looks great in testing and loses money live.

**Go-live gate** (printed by `rh-agent report`):
- [ ] 30+ closed shadow trades
- [ ] Expectancy above $0 per trade after the conservative fills
- [ ] Profit factor 1.2 or higher
- [ ] Max drawdown 10% or less
- [ ] No unexplained errors in the last two weeks
- [ ] LLM-approved trades beat the counterfactual (or you've turned the LLM off)

If the gate fails twice with two reasonable sets of settings, the edge probably isn't there.
Stop, or go back and design a different signal. Don't keep tweaking.

## Phase 3: Small live

- [ ] Fund the agentic account with an amount you'd be fine losing completely.
- [ ] Keep `config/risk.yaml` limits exactly as they were in shadow mode.
- [ ] Set `mode: live` in `config/risk.yaml` **and** `RH_AGENT_ALLOW_LIVE=yes` in `.env`.
      Both are required on purpose.
- [ ] Keep a shadow copy running alongside with its own data folder
      (`RH_AGENT_DATA=./data-shadow` and `mode: shadow`) so you can measure live vs. paper slippage.
- [ ] First week: check every order. Robinhood sends a push notification for every agent trade,
      and you can disconnect the agent from the app with one tap.

Stop immediately (`rh-agent kill`, then handle positions by hand in the app) if:
- the drawdown limit trips (this happens automatically),
- the agent does anything you can't explain from the journal,
- live results drift well away from the parallel shadow copy.

**Exit:** 20+ live trades with expectancy in line with shadow, slippage measured, zero risk-engine surprises.

## Phase 4: Scale or stop

- Add capital in steps (at most doubling per month), only while live keeps matching shadow.
- Re-run the gate every month. A strategy that worked can stop working.
- Upgrades, roughly in order of value:
  1. Resting stop orders at Robinhood, if Phase 1 showed they're supported (protects against
     gaps between cycles and overnight).
  2. A real news feed in the LLM context, alongside SEC filings.
  3. A backtest of the code-only signal over several years (it's deterministic, so it can be
     backtested; the LLM layer can't be, because the model may have seen those years).
  4. A market regime filter (skip entries when volatility is extreme).
  5. Options or crypto, only after equities have a proven live record.

---

## Known gaps in v0.1

- **Unverified tool schemas.** `market.py` needs Phase 1 before anything else.
- **Stops are checked by the loop, not resting at the broker.** Between cycles (15 minutes) and
  overnight, price can gap through a stop. The loss can exceed the planned 1% risk.
- **No exchange holiday calendar.** On holidays, cycles find no valid quotes or get review
  warnings. Harmless but noisy.
- **Daily loss limit uses all open P&L**, not just today's change. It's stricter than it needs to be.
- **Cash settlement.** Agentic cash accounts wait one business day for sale proceeds to settle.
  Check in Phase 1 that `buying_power` from `get_portfolio` reflects that.
- **One process per account.** Never run two live loops against the same account.
- **Shadow fills are simplified.** Orders fill fully when the quote crosses the limit, with no
  partial fills or queue position. Phase 3's parallel shadow copy measures the real difference.

You are responsible for every trade the agent places. This is not financial advice.
