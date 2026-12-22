"""Option-chain quality per stock, from Yahoo's option data (via yfinance), with Nasdaq's public data as backup.

A stock's chain is rated:

* ``good``    - weekly expirations (3+ expirations in the next 28 days) and at least ``MIN_OPEN_INTEREST`` contracts
                open across the near-the-money strikes of the two nearest expirations;
* ``thin``    - weekly expirations, but less open interest than that;
* ``monthly`` - listed options, but no weeklies;
* ``none``    - no listed options.

Results are cached in ``options_quality.json`` (committed with the site data) and refreshed once a day, a limited
number per run, so the hourly scan stays fast. Bid/ask spreads are not used: outside market hours they are stale.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

log = logging.getLogger(__name__)

NASDAQ_OPTIONS_URL = "https://api.nasdaq.com/api/quote/{symbol}/option-chain"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.nasdaq.com",
    "Referer": "https://www.nasdaq.com/",
}
WEEKLY_WINDOW_DAYS = 28
WEEKLY_MIN_EXPIRATIONS = 3
MIN_OPEN_INTEREST = 1000
LOOKAHEAD_DAYS = 35
MAX_LOOKUPS = 300
NEAR_MONEY_PCT = 10.0  # Yahoo returns every strike; count only those this close to the price
GIVE_UP_AFTER = 20  # stop a run when this many lookups in a row fail (source is down or limiting requests)
WORKERS = 6


def _num(x: Any) -> float:
    try:
        return float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def _count_window(exps: Iterable[dt.date], today: dt.date) -> int:
    return sum(1 for e in exps if today <= e <= today + dt.timedelta(days=WEEKLY_WINDOW_DAYS))


def _rate(has_options: bool, exp_window: int, oi: float, vol: float) -> Dict[str, Any]:
    weekly = exp_window >= WEEKLY_MIN_EXPIRATIONS
    if not has_options:
        rating = "none"
    elif not weekly:
        rating = "monthly"
    else:
        rating = "good" if oi >= MIN_OPEN_INTEREST else "thin"
    return {"rating": rating, "weekly": weekly, "expirations_28d": exp_window, "open_interest": int(oi),
            "volume": int(vol)}


def parse_chain(rows: Iterable[Dict[str, Any]], today: dt.date) -> Dict[str, Any]:
    """Rate a chain from Nasdaq's ``data.table.rows`` (expiry header rows followed by strike rows)."""
    per: Dict[dt.date, list] = {}
    cur: Optional[dt.date] = None
    for r in rows or []:
        grp = r.get("expirygroup")
        if grp:
            try:
                cur = dt.datetime.strptime(str(grp).strip(), "%B %d, %Y").date()
            except ValueError:
                cur = None
            if cur is not None:
                per.setdefault(cur, [])
            continue
        if cur is not None and r.get("strike"):
            per[cur].append(r)
    exps = sorted(per)
    oi = vol = 0.0
    for e in exps[:2]:
        for r in per[e]:
            oi += _num(r.get("c_Openinterest")) + _num(r.get("p_Openinterest"))
            vol += _num(r.get("c_Volume")) + _num(r.get("p_Volume"))
    return _rate(bool(exps), _count_window(exps, today), oi, vol)


def fetch_yahoo(symbol: str, today: dt.date, ticker_factory: Optional[Callable[[str], Any]] = None
                ) -> Optional[Dict[str, Any]]:
    """Rate one stock's chain from Yahoo; None if the request failed.

    yfinance returns an empty expiry list both for a stock without options and for some error answers. Only a real
    answer carries the stock's quote, so an empty list without a quote is a failure, not "none"."""
    try:
        if ticker_factory is None:
            import yfinance as yf

            ticker_factory = yf.Ticker
        t = ticker_factory(symbol.replace(".", "-").upper())
        exps = sorted(e for e in (dt.date.fromisoformat(x) for x in t.options) if e >= today)
        quote = getattr(t, "_underlying", None) or {}
        price = _num(quote.get("regularMarketPrice"))
        if not quote or (exps and price <= 0):
            return None
        oi = vol = 0.0
        for e in exps[:2]:
            chain = t.option_chain(e.isoformat())
            if chain.calls is None or chain.puts is None:
                return None
            for side in (chain.calls, chain.puts):
                near = side[(side["strike"] / price - 1).abs() * 100 <= NEAR_MONEY_PCT]
                oi += float(near["openInterest"].fillna(0).sum())
                vol += float(near["volume"].fillna(0).sum())
        return _rate(bool(exps), _count_window(exps, today), oi, vol)
    except Exception as exc:  # network, rate limit, changed answer
        log.debug("Yahoo options check failed for %s: %s", symbol, exc)
        return None


def fetch_chain(symbol: str, today: dt.date) -> Optional[Dict[str, Any]]:
    """Rate one stock's chain: Yahoo first, then Nasdaq. None if both failed (so a stale cache entry is kept)."""
    return fetch_yahoo(symbol, today) or fetch_nasdaq(symbol, today)


def fetch_nasdaq(symbol: str, today: dt.date, timeout: float = 8.0) -> Optional[Dict[str, Any]]:
    """Rate one stock's chain from Nasdaq; None if the request failed."""
    import requests

    params = {"assetclass": "stocks", "limit": 1000, "fromdate": today.isoformat(),
              "todate": (today + dt.timedelta(days=LOOKAHEAD_DAYS)).isoformat(), "excode": "oprac",
              "callput": "callput", "money": "at", "type": "all"}
    sym = symbol.replace("-", ".").upper()
    try:
        resp = requests.get(NASDAQ_OPTIONS_URL.format(symbol=sym), params=params, headers=HEADERS, timeout=timeout)
        if resp.status_code != 200:
            return None
        body = resp.json()
    except Exception as exc:  # network / JSON errors
        log.debug("Options check failed for %s: %s", symbol, exc)
        return None
    data = body.get("data") if isinstance(body, dict) else None
    rows = ((data or {}).get("table") or {}).get("rows") or []
    if data is None:
        # ``data: null`` with code 1001 means Nasdaq does not know the symbol: no listed options. Any other null
        # answer ("Something went wrong", share classes such as BRK.B) is treated as unknown, not as "none".
        status = (body.get("status") or {}) if isinstance(body, dict) else {}
        codes = {m.get("code") for m in (status.get("bCodeMessage") or []) if isinstance(m, dict)}
        if 1001 not in codes:
            return None
    return parse_chain(rows, today)


def resolve_options_map(symbols: Iterable[str], cache_path: Path, today: dt.date,
                        fetch: Callable[[str, dt.date], Optional[Dict[str, Any]]] = fetch_chain,
                        max_lookups: int = MAX_LOOKUPS, workers: int = WORKERS, pause: float = 0.0) -> Dict[str, Dict[str, Any]]:
    """Options rating for ``symbols``: cached entries checked today are reused; the rest (oldest first, up to
    ``max_lookups``) are fetched. Returns only the requested symbols that have a rating."""
    cache: Dict[str, Dict[str, Any]] = {}
    if cache_path.exists():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cache = {str(k).upper(): v for k, v in loaded.items() if isinstance(v, dict)}
        except Exception:
            cache = {}
    wanted = sorted({str(s).upper() for s in symbols})
    today_s = today.isoformat()
    stale = [s for s in wanted if cache.get(s, {}).get("checked") != today_s]
    stale.sort(key=lambda s: cache.get(s, {}).get("checked") or "")  # never-checked first, then oldest
    todo = stale[:max_lookups]
    ok = 0
    if todo:
        tried = 0
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for i in range(0, len(todo), GIVE_UP_AFTER):
                batch = todo[i:i + GIVE_UP_AFTER]
                ok_before = ok
                for sym, res in zip(batch, pool.map(lambda s: fetch(s, today), batch)):
                    tried += 1
                    if res is not None:
                        cache[sym] = dict(res, checked=today_s)
                        ok += 1
                if ok == ok_before and len(batch) == GIVE_UP_AFTER:
                    log.warning("Options check: stopped after %d lookups, the last %d all failed; keeping the stored "
                                "ratings.", tried, len(batch))
                    break
                if pause and i + GIVE_UP_AFTER < len(todo):
                    time.sleep(pause)
        log.info("Options check: %d of %d stocks refreshed (%d still stale)", ok, len(todo), len(stale) - ok)
    if todo and ok:
        # Keep the file small: drop entries not checked for 30 days.
        cutoff = (today - dt.timedelta(days=30)).isoformat()
        cache = {k: v for k, v in cache.items() if (v.get("checked") or "") >= cutoff}
        try:
            cache_path.write_text(json.dumps(dict(sorted(cache.items())), indent=0), encoding="utf-8")
        except Exception as exc:
            log.warning("Could not save %s: %s", cache_path, exc)
    return {s: cache[s] for s in wanted if s in cache}
