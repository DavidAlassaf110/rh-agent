# Changelog

Log every strategy or risk-setting change here with the date and the journal folder it starts.
Stats from different settings shouldn't be mixed (see GAMEPLAN.md, Phase 2).

## 0.2.0
- `rh-agent backtest`: offline backtest on CSV daily prices (simple or Yahoo format), with
  synthetic sample files in `sample_data/`.
- `rh-agent demo`: the whole agent on a seeded simulated market with an offline reviewer.
- Reviewer decisions are reused per symbol per day (error rejections excepted).
- Strict config validation; one-line errors for bad input; `report --db`.
- CI runs on pushes and PRs to `main` and smoke-tests the offline commands.
- `AGENTS.md` (replaces `CLAUDE.md`) and `AI_USAGE.md`.

## 0.1.0
- Initial scaffold: shadow/live brokers, risk engine, Claude reviewer, SQLite journal, CLI.
- Strategy `rsi-dip-uptrend-v0`. Journal: `data/`.
