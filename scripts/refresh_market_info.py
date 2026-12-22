"""Refresh earnings dates and option-chain ratings for every stock the site can list, from Yahoo.

Yahoo turns away these requests from GitHub's servers, so run this on a normal machine about once a week and commit
the two files it writes (it takes a few minutes):

    python scripts/refresh_market_info.py
    git add universe/earnings_dates.json options_quality.json && git commit -m "Refresh earnings and options" && git push

The site ignores earnings dates older than two weeks and drops option ratings not checked for 30 days.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export_site  # noqa: E402
import options_check  # noqa: E402
from providers import read_symbol_lines  # noqa: E402

MIN_PRICE = 9.0  # the site lists stocks from $10; leave a little room
MIN_DOLLAR_VOLUME = 5e6


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--max-options", type=int, default=700, help="Most option chains to look up in one run")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    today = dt.datetime.now(ZoneInfo("America/New_York")).date()
    ratings_path = ROOT / "options_quality.json"
    symbols: set[str] = set(json.loads(ratings_path.read_text())) if ratings_path.exists() else set()
    listed = set(symbols)
    for name in ("sp500.txt", "nasdaq100.txt", "nyse.txt", "nasdaq.txt"):
        symbols |= set(read_symbol_lines((ROOT / "universe" / name).read_text(encoding="utf-8")))

    liquid: set[str] = set()

    def fetch_quotes(tickers):
        quotes = export_site.fetch_yahoo_quotes(tickers)
        for q in quotes:
            price = q.get("regularMarketPrice") or 0
            if price >= MIN_PRICE and price * (q.get("averageDailyVolume3Month") or 0) >= MIN_DOLLAR_VOLUME:
                liquid.add(str(q["symbol"]).upper().replace("-", "."))
        return quotes

    calendar = export_site._fetch_yahoo_earnings_calendar(symbols, today, fetch_quotes=fetch_quotes)
    if calendar is None:
        print("Yahoo did not answer; nothing was changed.")
        return 1
    keep = listed | {s for s in symbols if s.replace("-", ".") in liquid}
    calendar = {s: v for s, v in sorted(calendar.items()) if s in keep}
    export_site.EARNINGS_FILE.write_text(
        json.dumps({"updated": today.isoformat(), "calendar": calendar}, indent=0), encoding="utf-8")
    print(f"Saved {len(calendar)} earnings dates. Rating option chains for {len(keep)} stocks...", flush=True)
    # Never-rated and oldest first, a slow trickle so Yahoo does not start refusing. If it does, run this again later:
    # it continues with the stocks that are left.
    before = len(json.loads(ratings_path.read_text())) if ratings_path.exists() else 0
    rated = options_check.resolve_options_map(keep, ratings_path, today, fetch=options_check.fetch_yahoo,
                                              max_lookups=args.max_options, workers=3, pause=2.0)
    left = sum(1 for s in keep if rated.get(s, {}).get("checked") != today.isoformat())
    print(f"{len(rated)} stocks have a rating ({before} before); {left} not refreshed today.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
