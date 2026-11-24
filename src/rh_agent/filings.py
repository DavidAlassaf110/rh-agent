"""Recent SEC filings per ticker from EDGAR (free, official). Context for the LLM reviewer.

SEC requires a descriptive User-Agent with contact info: set SEC_USER_AGENT in .env,
e.g. SEC_USER_AGENT="Jane Doe jane@example.com". Failures return [] (never block a cycle).
"""

from __future__ import annotations

import json
import os
import time
from datetime import date, timedelta
from pathlib import Path

import httpx

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
INTERESTING = {"8-K", "10-Q", "10-K", "S-1", "S-3", "424B5", "SC 13D", "4"}


def _headers() -> dict:
    return {"User-Agent": os.environ.get("SEC_USER_AGENT", "rh-agent contact@example.com")}


async def _cik_map(client: httpx.AsyncClient, cache: Path) -> dict[str, int]:
    if cache.exists() and time.time() - cache.stat().st_mtime < 7 * 86400:
        return json.loads(cache.read_text())
    r = await client.get(TICKERS_URL, headers=_headers())
    r.raise_for_status()
    m = {v["ticker"].upper(): int(v["cik_str"]) for v in r.json().values()}
    cache.write_text(json.dumps(m))
    return m


async def recent_filings(symbols: list[str], lookback_days: int, cache_dir: Path) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {s: [] for s in symbols}
    since = date.today() - timedelta(days=lookback_days)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            ciks = await _cik_map(client, cache_dir / "sec_tickers.json")
            for sym in symbols:
                cik = ciks.get(sym.upper())
                if not cik:
                    continue
                r = await client.get(SUBMISSIONS_URL.format(cik=cik), headers=_headers())
                if r.status_code != 200:
                    continue
                recent = r.json().get("filings", {}).get("recent", {})
                for form, filed, desc in zip(recent.get("form", []), recent.get("filingDate", []),
                                             recent.get("primaryDocDescription", [])):
                    if form in INTERESTING and date.fromisoformat(filed) >= since:
                        out[sym].append({"form": form, "filed": filed, "description": desc})
    except Exception:
        pass
    return out
