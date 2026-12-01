# Sample data (synthetic)

**These are not real market prices.** They're seeded random walks made by
`scripts/make_sample_data.py`, so anyone can try `rh-agent backtest` without downloading data.
Running the script again produces identical files.

| File | Format | Shape |
|---|---|---|
| `DEMO_UPTREND.csv` | `date,close` | ~3 years trending up, with occasional sharp dips |
| `DEMO_ROLLOVER.csv` | `date,close` | rises for ~18 months, then drifts down |
| `DEMO_YAHOO.csv` | Yahoo Finance export | ~2 years; includes one `null` row like real Yahoo exports |

Dates are plain weekdays, so market holidays aren't skipped.

To backtest a real stock, download its daily history as CSV (for example from Yahoo Finance:
Historical Data → Download) and pass that file instead. At least 211 daily rows are needed.
