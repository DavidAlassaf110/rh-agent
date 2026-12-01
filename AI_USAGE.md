# AI usage

This project was built with a lot of AI help, and this file says exactly how much. Short
version: an AI wrote nearly all of the code, tests and documentation. My part was choosing the
idea, directing the work, and checking the result, and the sections at the end are mine to fill in.

## Tools

- **Claude (Anthropic), model Claude Opus 5.5, in the claude.ai app.** One long conversation
  across two sessions: November 24 and November 30, 2026. Claude worked in a cloud sandbox
  where it could write files, run Python and pytest, and search the web.
- Nothing else (no Copilot, no other assistant).

## What I did and what the AI did

| Step | Me | Claude |
|---|---|---|
| Idea | Asked for Robinhood trading app ideas that improve win rates, then for the highest- and lowest-risk ones, then picked the autonomous LLM trading agent | Brainstormed 11 ideas, pointed out that win rate is the wrong target (expectancy is), and ranked them by risk |
| Research | | Searched the web for Robinhood's official APIs and found its Agentic Trading MCP server and published tool list |
| Design | Asked how the agent would work and what it would connect to | Designed the architecture: code finds candidates, the LLM can only approve or reject, a plain-code risk engine gates every order |
| Build | Asked for a game plan and a GitHub-ready repo | Wrote every module, the tests, GAMEPLAN.md and the first README (the first commit) |
| Capstone fit | Gave Claude the IS 4010 assignment and asked it to adapt the project | Added the offline `backtest` and `demo` commands, input validation, CI, this file, AGENTS.md and the README |

**How to read the git history:** commits authored by **Claude** were made by the AI in its
sandbox. Commits under my name are my own work.

## Where AI genuinely helped

- **Turning a vague goal into a real design.** "Improve win rates" became "measure
  expectancy and don't trust a strategy until there's enough evidence", which shaped everything
  else: the journal, the counterfactual tracking, and the go-live checklist.
- **Safety thinking I wouldn't have come up with alone:** keeping order tools away from the
  LLM, requiring two locks for live trading, failing closed on errors, and allowing exits
  even after the daily loss limit (you always want to be able to get out).
- **Testing discipline.** It wrote tests with hand-worked expected values and showed the working
  in comments, then deliberately broke the code to check the tests would notice (see below).

## Where AI was wrong or misleading, and how it was caught

Most of these were caught by Claude itself while running tests, simulations or code reviews in
its sandbox. I've said so where that's the case, because claiming I found them would be dishonest.

1. **The Robinhood connection has never been tested against the real service.** Claude's sandbox
   was blocked from reaching Robinhood, and Robinhood doesn't publish full input and output
   formats. The argument and field names in `market.py` are educated guesses. Claude said so
   plainly and put the verification step in GAMEPLAN.md (Phase 1). **This is still unresolved.**
2. **Information that changed between sources.** Early on, Claude said Agentic Trading was
   "equities only", which matched launch coverage from May 2026. A later Robinhood support page
   listed options and crypto tools too, because the beta had expanded. Lesson: check the date on
   anything about a product that's still changing.
3. **Tests that passed against a broken implementation.** After writing the backtest tests,
   Claude deliberately introduced four bugs to check the tests would catch them. One survived:
   if the signal accidentally saw today's closing price twice (a lookahead bug), every test still
   passed. Claude added a test that pins exactly which prices the signal can see
   (`test_signal_sees_past_closes_plus_today_only`) and confirmed it now catches that bug.
4. **A simulation that looked like proof but wasn't.** A randomized 120-day run was meant to
   exercise the counterfactual feature (paper-trading the trades the reviewer rejects). The
   counterfactual made zero trades. Looking at the journal showed why: the random test reviewer
   happened to approve all 6 candidates, so that path never ran. The feature is covered by a
   unit test instead (`test_llm_rejection_goes_to_counterfactual_only`).
5. **Rounding bug in order prices.** Buy limits were rounded to the nearest cent, which could
   land *below* the asking price, so the order would never fill. Caught in Claude's own code
   review; prices are now rounded up for buys and down for sells, with a test.
6. **Stuck stop-loss orders.** Stale orders were only cancelled for entries. An exit that didn't
   fill would sit there forever and block every later exit for that stock. Caught in review;
   fixed and tested.
7. **Positions sized to zero.** The simulation showed that a $1,000 account at 1% risk can't buy
   even one share of many large-cap stocks, so signals were silently skipped. Now the agent
   says so, there's a `fractional_shares` option, and the demo uses $10,000.
8. **Paying for the same LLM answer all day.** While building the demo, Claude noticed that a
   rejected candidate was sent back to the LLM every 15 minutes. Its first fix (reuse the day's
   decision) introduced a new problem: one API error would block that stock all day. The final
   version reuses real decisions but not error rejections.
9. **Typos in the risk file were silently ignored.** The config library drops unknown settings by
   default, so `max_positons: 3` would leave the real limit unchanged without any warning.
   Unknown settings are now an error, with a test.
10. **Unreadable errors.** The first version dumped long tracebacks for network errors. The first
    fix then reported the wrong cause (`CancelledError` instead of the real connection error).
    Caught by running the command and reading the output.
11. **Sample data that didn't do its job.** The first synthetic price files produced zero trades,
    because the simulated dips dragged prices below the trend line. The Yahoo-format file also had
    days where the High was below the Close. Caught by looking at the output and the data; fixed
    in `scripts/make_sample_data.py`.

## What I checked myself

> **To complete before submitting.** List what you personally verified, for example: ran
> `pytest` and the README commands on your own machine, read through `risk.py` and checked one of
> the hand-worked test values yourself, tried your own bad inputs, opened the journal database.
> Only list what you actually did.

## What I'd do differently next time

> **To complete before submitting.** Your own reflection, in your own words. Things to consider:
> whether you'd have learned more writing parts yourself, how you'd check AI-written code
> earlier, whether you'd pick a smaller scope, and anything that surprised you in the list above.
