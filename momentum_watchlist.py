"""Momentum watchlist: strong stocks that made a big move and are now going quiet near their 21 EMA.

Based on the published process of Oliver Wiedmaier (Voyage Trading Report). It is a list of charts to review, not a
strategy: no entries, stops, alerts or ledger. Traded mechanically (buy the range-expansion day, stop at its low), these
rules won 26% of 2,229 trades over 2017-2026 and did no better than similar stocks that were not tight.

All checks use closed daily bars:

* Liquid and volatile: price >= $10, 20-day average dollar volume >= $10M, ATR(14) >= 4% of price.
* Strong: up 30%+ in 1 month, 50%+ in 3 months or 100%+ in 1 year, or a relative-strength rank of 90+.
* Earlier move: a 10%+ day on 2x volume (last 10 sessions), a 20%+ gain in 5 days (last 40), or three 2%+ up days in a
  row on above-average volume (last 20).
* Trend and place: 21 EMA above the 50 EMA, close from 1 ATR below to 1.5 ATR above the 21 EMA.
* Tightness: (1) ATR lower than 5 sessions ago, (2) the last 3 daily ranges smaller than the 10 before them, (3) the
  last 2 closes within half an ATR. TIGHT passes all three, TIGHTENING two; other stocks are not listed.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Any, Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

from screener import CONFIG, drop_open_bar

log = logging.getLogger(__name__)

MIN_PRICE, MIN_DOLLAR_VOL, MIN_ATR_PCT = 10.0, 10_000_000.0, 4.0
MIN_1M, MIN_3M, MIN_1Y, MIN_RS = 30.0, 50.0, 100.0, 90.0
GAP_MIN, GAP_VOL_X, GAP_SESSIONS = 0.10, 2.0, 10
LEG_MIN, LEG_SESSIONS = 0.20, 40
DEMAND_MIN, DEMAND_SESSIONS = 0.02, 20
MIN_D21, MAX_D21 = -1.0, 1.5       # close's distance from the 21 EMA, in ATRs
MAX_CLOSE_SPREAD = 0.5             # last two closes, in ATRs
MIN_BARS = 80


def _last_true(mask: np.ndarray, sessions: int) -> Optional[int]:
    """Index of the latest True within the last ``sessions`` bars, or None."""
    n = len(mask)
    hits = np.flatnonzero(mask[max(0, n - sessions):])
    return int(hits[-1]) + max(0, n - sessions) if len(hits) else None


def scan_symbol(daily: Optional[pd.DataFrame], symbol: str, now: dt.datetime, cfg: Dict[str, Any] = CONFIG,
                rs_rank: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Return the stock's watchlist row (TIGHT or TIGHTENING), or None."""
    if daily is None or len(daily) < MIN_BARS:
        return None
    df = drop_open_bar(daily.sort_index(), "1d", now=now, cfg=cfg)
    n = len(df)
    if n < MIN_BARS:
        return None
    h, l, c, v = (df[k].to_numpy(float) for k in ("high", "low", "close", "volume"))
    last = float(c[-1])
    if last < MIN_PRICE or float(np.mean(c[-20:] * v[-20:])) < MIN_DOLLAR_VOL:
        return None
    prev = np.r_[np.nan, c[:-1]]
    tr = np.nanmax(np.vstack([h - l, np.abs(h - prev), np.abs(l - prev)]), axis=0)
    atr = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy()
    a = float(atr[-1])
    atr_pct = a / last * 100.0
    if not np.isfinite(a) or a <= 0 or atr_pct < MIN_ATR_PCT:
        return None
    cs = pd.Series(c)
    e21 = float(cs.ewm(span=21, adjust=False).mean().iloc[-1])
    e50 = float(cs.ewm(span=50, adjust=False).mean().iloc[-1])
    d21 = (last - e21) / a
    if e21 <= e50 or not MIN_D21 <= d21 <= MAX_D21:
        return None

    def perf(k: int) -> Optional[float]:
        return (last / float(c[-1 - k]) - 1.0) * 100.0 if n > k and c[-1 - k] > 0 else None

    m1, m3, y1 = perf(21), perf(63), perf(252)
    strong = any(x is not None and x >= lim for x, lim in ((m1, MIN_1M), (m3, MIN_3M), (y1, MIN_1Y), (rs_rank, MIN_RS)))
    if not strong:
        return None

    avgv = pd.Series(v).shift(1).rolling(50).mean().to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        chg = c / prev - 1.0
        gain5 = np.r_[np.full(5, np.nan), c[5:] / c[:-5] - 1.0]
        gap = _last_true((chg >= GAP_MIN) & (v >= GAP_VOL_X * avgv), GAP_SESSIONS)
        leg = _last_true(gain5 >= LEG_MIN, LEG_SESSIONS)
        dem = (chg > DEMAND_MIN) & (v > avgv)
    dem3 = np.r_[False, False, dem[2:] & dem[1:-1] & dem[:-2]]
    demand = _last_true(dem3, DEMAND_SESSIONS)
    if gap is not None:
        move, at, size = "GAP", gap, float(chg[gap])
    elif leg is not None:  # the strongest 5-day gain in the window
        lo = max(0, n - LEG_SESSIONS)
        at = lo + int(np.nanargmax(gain5[lo:]))
        move, size = "LEG", float(gain5[at])
    elif demand is not None:
        move, at, size = "DEMAND", demand, float(c[demand] / c[demand - 3] - 1.0)
    else:
        return None

    rng = h - l
    base_rng = float(np.mean(rng[-13:-3]))
    range_x = float(np.mean(rng[-3:])) / base_rng if base_rng > 0 else None
    spread = abs(float(c[-1] - c[-2])) / a
    checks = {"atr_falling": bool(atr[-1] < atr[-6]), "ranges_shrinking": bool(range_x is not None and range_x < 1.0),
              "tight_closes": bool(spread <= MAX_CLOSE_SPREAD)}
    passed = sum(checks.values())
    if passed < 2:
        return None
    rnd = lambda x, k=1: None if x is None or not np.isfinite(x) else round(float(x), k)  # noqa: E731
    return {
        "symbol": symbol, "status": "TIGHT" if passed == 3 else "TIGHTENING", **checks,
        "as_of": str(pd.Timestamp(df.index[-1]).date()), "last_close": round(last, 2),
        "perf_1m": rnd(m1), "perf_3m": rnd(m3), "perf_1y": rnd(y1), "rs_rank": rnd(rs_rank),
        "move": move, "move_pct": rnd(size * 100.0), "move_date": str(pd.Timestamp(df.index[at]).date()),
        "atr_pct": rnd(atr_pct, 2), "range_x": rnd(range_x, 2), "close_spread_atr": rnd(spread, 2),
        "ema21": round(e21, 2), "dist_ema21_pct": rnd((last / e21 - 1.0) * 100.0, 2),
        "off_high_pct": rnd((last / float(np.max(h[-60:])) - 1.0) * 100.0),
    }


def scan(provider: Any, symbols: Iterable[str], now: dt.datetime, lookback_days: int = 500,
         cfg: Dict[str, Any] = CONFIG, rs_ranks: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
    """Scan ``symbols`` from cached daily bars: TIGHT first, then the smallest recent ranges."""
    ranks = rs_ranks or {}
    rows: List[Dict[str, Any]] = []
    for sym in symbols:
        try:
            df = provider.fetch_ohlcv(sym, "1d", lookback_days=lookback_days, refresh_cache=False)
            r = scan_symbol(df, sym, now, cfg, rs_rank=ranks.get(sym))
        except Exception as exc:
            log.debug("Momentum watchlist skipped %s: %s", sym, exc)
            continue
        if r is not None:
            rows.append(r)
    rows.sort(key=lambda r: (r["status"] != "TIGHT", r["range_x"] if r["range_x"] is not None else 9.0, r["symbol"]))
    return rows
