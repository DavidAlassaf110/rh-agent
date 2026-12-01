"""Regenerate the synthetic price files in sample_data/.

These are NOT real market prices. They're seeded random walks shaped to exercise the
strategy (an uptrend with sharp dips, a trend that rolls over, and a Yahoo-style export),
so anyone can run `rh-agent backtest` without downloading data. Same seed -> same files.

    python scripts/make_sample_data.py
"""

from __future__ import annotations

import csv
import random
from datetime import date, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "sample_data"


def business_days(start: date, n: int) -> list[date]:
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def walk(rng: random.Random, n: int, start: float, drift, vol: float, dip_prob: float) -> list[float]:
    """Daily closes. `drift` is a function of the day index so the trend can change over time.
    With probability dip_prob a 4-7 day selloff starts, which is what pushes RSI down."""
    prices, p, dip_left = [], start, 0
    for i in range(n):
        if dip_left == 0 and rng.random() < dip_prob:
            dip_left = rng.randint(4, 7)
        step = rng.gauss(drift(i), vol)
        if dip_left:
            step -= rng.uniform(0.012, 0.022)
            dip_left -= 1
        p = max(1.0, p * (1 + step))
        prices.append(round(p, 2))
    return prices


def write_simple(name: str, days: list[date], closes: list[float]) -> None:
    with open(OUT / name, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "close"])
        w.writerows([d.isoformat(), c] for d, c in zip(days, closes))


def write_yahoo(name: str, rng: random.Random, days: list[date], closes: list[float]) -> None:
    with open(OUT / name, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Open", "High", "Low", "Close", "Adj Close", "Volume"])
        for i, (d, c) in enumerate(zip(days, closes)):
            if i == 400:  # Yahoo exports sometimes contain a row of nulls
                w.writerow([d.isoformat(), "null", "null", "null", "null", "null", "null"])
                continue
            # Adj Close (c) sits slightly below Close, as if adjusted for dividends
            close = round(c * 1.01, 2)
            o = round(close * (1 + rng.gauss(0, 0.004)), 2)
            hi, lo = round(max(o, close) * 1.006, 2), round(min(o, close) * 0.994, 2)
            w.writerow([d.isoformat(), o, hi, lo, close, c, rng.randint(2_000_000, 9_000_000)])


def main() -> None:
    OUT.mkdir(exist_ok=True)
    rng = random.Random(4010)
    days = business_days(date(2023, 1, 2), 756)  # ~3 years

    write_simple("DEMO_UPTREND.csv", days, walk(rng, 756, 50.0, lambda i: 0.0020, 0.011, 0.015))
    # Rises for ~18 months, then rolls over into a slow decline
    write_simple("DEMO_ROLLOVER.csv", days,
                 walk(rng, 756, 80.0, lambda i: 0.0020 if i < 380 else -0.0006, 0.012, 0.015))
    yahoo_days = business_days(date(2024, 1, 1), 504)  # ~2 years
    write_yahoo("DEMO_YAHOO.csv", rng, yahoo_days, walk(rng, 504, 120.0, lambda i: 0.0020, 0.010, 0.012))
    print(f"wrote sample files to {OUT}")


if __name__ == "__main__":
    main()
