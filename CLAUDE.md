# Notes for Claude Code working in this repo

- `src/rh_agent/risk.py` must stay pure: no network, no LLM calls, no clock reads. Every change
  to it needs a test in `tests/test_risk.py`.
- The LLM must never get a tool that places or cancels orders. It only returns decisions via
  `submit_decisions`; `orchestrator.py` sizes, risk-checks and submits.
- Only `brokers.LiveBroker` may call `RobinhoodMCP.call(..., allow_write=True)`.
- All Robinhood argument names and response parsing live in `src/rh_agent/market.py`. When
  fixing them, save a scrubbed sample response under `tests/fixtures/` and add a parser test.
- Never weaken a limit in `config/risk.yaml` as a side effect of another change.
- Run `pytest -q` before every commit.
