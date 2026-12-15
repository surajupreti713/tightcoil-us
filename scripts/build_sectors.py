"""Build universe/sectors.json: a bundled symbol -> sector map for the site.

Yahoo rejects company-info lookups from GitHub Actions runners, so sectors are fetched here (on a normal
machine) and committed. Re-run occasionally to pick up new listings:

    python scripts/build_sectors.py            # S&P 500 + Nasdaq-100 + NYSE universe files
    python scripts/build_sectors.py --retry    # also retry symbols previously stored as "Other"
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import yfinance as yf  # noqa: E402

from export_site import _normalize_sector_name  # noqa: E402
from providers import format_yf_ticker, read_symbol_lines  # noqa: E402

OUT = ROOT / "universe" / "sectors.json"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--retry", action="store_true", help="Retry symbols stored as Other")
    ap.add_argument("--sleep", type=float, default=0.15, help="Pause between lookups (seconds)")
    args = ap.parse_args()

    symbols: list[str] = []
    for name in ("sp500.txt", "nasdaq100.txt", "nyse.txt"):
        symbols += read_symbol_lines((ROOT / "universe" / name).read_text(encoding="utf-8"))
    symbols = sorted(set(symbols))
    sectors: dict[str, str] = json.loads(OUT.read_text()) if OUT.exists() else {}
    cache = ROOT / "cache" / "sectors.json"
    if cache.exists():
        for k, v in json.loads(cache.read_text()).items():
            if v and v != "Other":
                sectors.setdefault(k.upper(), v)
    todo = [s for s in symbols if s not in sectors or (args.retry and sectors[s] == "Other")]
    print(f"{len(symbols)} symbols, {len(todo)} to look up", flush=True)
    failures = 0
    for i, sym in enumerate(todo, 1):
        try:
            info = yf.Ticker(format_yf_ticker(sym)).info or {}
            sectors[sym] = _normalize_sector_name(info.get("sector"))
        except Exception:
            failures += 1
        if i % 100 == 0:
            OUT.write_text(json.dumps(sectors, indent=0, sort_keys=True))
            print(f"{i}/{len(todo)} done, {failures} failed", flush=True)
        time.sleep(args.sleep)
    OUT.write_text(json.dumps(sectors, indent=0, sort_keys=True))
    known = sum(1 for v in sectors.values() if v != "Other")
    print(f"Wrote {OUT} ({len(sectors)} symbols, {known} with a sector, {failures} lookups failed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
