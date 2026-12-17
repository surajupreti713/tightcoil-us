"""Volume-event pullback setup (daily bars), backtested in ``scripts/backtest_pullbacks.py``.

* Event day (a closed daily bar): volume >= 2x its prior 50-day average, close up >= 4% on the day, a close in
  the upper half of the day's range, and a close above the 9 and 21 EMAs (a trend setup, not a downtrend bounce).
* Setup: for up to ``EVENT_WINDOW`` sessions after the event, wait for price to trade down to the 9 EMA (the
  previous day's value, so it is known before the session opens) while the event-day low holds.
* Trigger: the first touch. The buy is at that 9 EMA level (or the open, if the day opens below it).
* Stop: just under the event-day low. For a gap-up whose 9 EMA is still below that low when touched, the stop is
  1.5x ATR(14) below the buy level instead (and trading below the event low does not cancel it). Target: 2R. Time exit: 20 sessions. No failed-breakout exit.

Triggered setups become trades in their own ledger (``pullbacks_ledger.json``), separate from breakout trades.

Base pullback (``scan_base_symbol``), also backtested there:

* Base: the highest high 25-150 sessions back is the prior peak; from it the stock fell 12-35% and spent 30+ sessions
  building the base. Arm day: a new 20-day high within 5% below / 10% above that peak, with close > 50 EMA > 200 EMA.
* Setup: within ``BASE_WINDOW`` sessions of the latest local high (a new high restarts the clock), wait for price to
  trade down to the 21 EMA (previous day's value). The setup is cancelled by a close below the 50 EMA.
* Only stocks whose ADR% (20-day average of high/low - 1) is at least ``BASE_MIN_ADR`` qualify.
* While waiting, a setup whose price is between the 21 and 9 EMA is shown as IN_ZONE (about to reach the buy level).
* Trigger: the first touch, bought at that level (or the open, if below). Stop: 1.5x ATR(14) below the level, intraday.
  Exit: a daily close below the 50 EMA (not judged on the buy day), or after 120 sessions; no fixed target.
  Ledger: ``base_pullbacks_ledger.json``.
"""
from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

import trade_ledger as tl
from screener import CONFIG, drop_open_bar

log = logging.getLogger(__name__)

EVENT_VOL_MULT = 2.0
EVENT_MIN_GAIN = 0.08      # v2: event days up 8%+ (4-6% events barely made money in the backtest)
EVENT_MIN_CLOSE_POS = 0.5
EVENT_WINDOW = 20
VOLEV_ATR_MULT = 2.0       # v2 stop: 2 ATR below the buy
STOP_BUFFER = 0.995
EMA_SPAN = 9
REGISTER_MAX_AGE_SESSIONS = 3  # only open ledger trades for touches this recent (first run / missed scans)


def _event_mask(df: pd.DataFrame) -> np.ndarray:
    h, l, c, v = (df[k].to_numpy(float) for k in ("high", "low", "close", "volume"))
    avgv = pd.Series(v).shift(1).rolling(50).mean().to_numpy()
    prev = np.r_[np.nan, c[:-1]]
    span = h - l
    pos = np.divide(c - l, span, out=np.zeros_like(c), where=span > 0)
    with np.errstate(invalid="ignore", divide="ignore"):
        return (v >= EVENT_VOL_MULT * avgv) & (c / prev - 1 >= EVENT_MIN_GAIN) & (pos >= EVENT_MIN_CLOSE_POS)


def _down_up_volume(cl: np.ndarray, v: np.ndarray, start: int, end: int) -> Tuple[bool, Optional[float]]:
    """Pullback days ``start``..``end``-1: (down-day volume lighter than up-day volume, their ratio).

    No down day passes; down days with no up day fail."""
    downs = [k for k in range(start, end) if cl[k] < cl[k - 1]]
    ups = [k for k in range(start, end) if cl[k] >= cl[k - 1]]
    if not downs:
        return True, None
    if not ups:
        return False, None
    ratio = float(np.mean(v[downs]) / np.mean(v[ups]))
    return ratio < 1.0, round(ratio, 2)


def scan_symbol(daily: Optional[pd.DataFrame], symbol: str, now: dt.datetime,
                cfg: Dict[str, Any] = CONFIG) -> Optional[Dict[str, Any]]:
    """Return the stock's live volume-pullback setup (WATCH or TRIGGERED), or None.

    v2 rules (research Dec 2026): an event day of 2x+ volume, up 8%+, closing in the upper half of its range and
    above its 9 and 21 EMAs. Within 20 sessions buy the first touch of the prior day's 9 EMA, provided the pullback
    held the event day's midpoint (any low below it before the touch kills the setup) and volume on its down days was
    lighter than on its up days. Stop 2 ATR below the buy; half off at +1R, the rest exits on a daily close below the
    21 EMA (trade_ledger rule ``pullback_half21``).

    Uses closed daily bars for the event and EMAs; a still-forming daily bar (during the session) can trigger.
    """
    if daily is None or len(daily) < 80:
        return None
    df = daily.sort_index()
    closed = drop_open_bar(df, "1d", now=now, cfg=cfg)
    forming = df.iloc[len(closed):] if len(closed) < len(df) else None
    if len(closed) < 80:
        return None
    c = closed["close"].astype(float)
    ema9 = c.ewm(span=EMA_SPAN, adjust=False).mean().to_numpy()
    ema21 = c.ewm(span=21, adjust=False).mean().to_numpy()
    ema50 = c.ewm(span=50, adjust=False).mean().to_numpy()
    ema200 = c.ewm(span=200, adjust=False).mean().to_numpy()
    o, h, l, cl, v = (closed[k].to_numpy(float) for k in ("open", "high", "low", "close", "volume"))
    n = len(closed)
    events = np.flatnonzero(_event_mask(closed))
    events = events[events >= n - EVENT_WINDOW]
    # Trend setups only: the event day must close above its 9 and 21 EMAs, so the later 9 EMA touch is a pullback
    # from above (not a bounce inside a downtrend that never got back above the EMA).
    events = np.array([e for e in events if cl[e] > max(ema9[e], ema21[e])], dtype=int)
    if not len(events):
        return None
    avgv = pd.Series(v).shift(1).rolling(50).mean().to_numpy()
    prev_c = np.r_[np.nan, cl[:-1]]
    tr = np.nanmax(np.vstack([h - l, np.abs(h - prev_c), np.abs(l - prev_c)]), axis=0)
    atr = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy()
    dates = closed.index
    has_forming = forming is not None and len(forming) > 0

    # Most recent event first: a newer event restarts the setup.
    for e in events[::-1]:
        mid = float((h[e] + l[e]) / 2.0)
        base = {
            "symbol": symbol,
            "event_date": str(pd.Timestamp(dates[e]).date()),
            "event_gain_pct": round(float(cl[e] / cl[e - 1] - 1) * 100, 2),
            "event_vol_x": round(float(v[e] / avgv[e]), 2) if avgv[e] > 0 else None,
            "event_low": round(float(l[e]), 2),
            "event_mid": round(mid, 2),
            "uptrend": bool(cl[e] > ema50[e] > ema200[e]),
            "adr_pct": round(float(_adr_pct(h, l)[-1]), 2),
        }
        state, trig = "WATCH", None
        for u in range(e + 1, n):
            if u - (e + 1) >= EVENT_WINDOW:
                state = "EXPIRED"
                break
            lvl = float(ema9[u - 1])
            if l[u] <= lvl:
                ok, _ = _down_up_volume(cl, v, e + 1, u)
                entry = min(float(o[u]), lvl)
                state, trig = ("TRIGGERED", (u, entry, lvl, entry - VOLEV_ATR_MULT * float(atr[u - 1]))) if ok \
                    else ("FILTERED", None)
                break
            if l[u] < mid:
                state = "BROKEN"  # the pullback lost the event day's midpoint
                break
        sessions_used = n - (e + 1)
        if state == "WATCH" and has_forming and sessions_used < EVENT_WINDOW:
            fb = forming.iloc[-1]
            lvl = float(ema9[-1])
            if float(fb["low"]) <= lvl:
                ok, _ = _down_up_volume(cl, v, e + 1, n)
                entry = min(float(fb["open"]), lvl)
                state, trig = ("TRIGGERED", (n, entry, lvl, entry - VOLEV_ATR_MULT * float(atr[-1]))) if ok \
                    else ("FILTERED", None)
            elif float(fb["low"]) < mid:
                state = "BROKEN"
        if state in ("EXPIRED", "BROKEN", "FILTERED"):
            return None
        if state == "WATCH" and sessions_used >= EVENT_WINDOW:
            return None
        last_close = float(forming["close"].iloc[-1]) if has_forming else float(cl[-1])
        acc_ok, acc_ratio = _down_up_volume(cl, v, e + 1, n if state == "WATCH" else trig[0])
        out = dict(base, status=state, last_close=round(last_close, 2), days_since_event=int(n - e - 1),
                   sessions_left=int(max(0, EVENT_WINDOW - sessions_used)), acc_ok=bool(acc_ok),
                   down_up_vol=acc_ratio, stop_kind="atr2")
        if state == "WATCH":
            lvl = float(ema9[-1])
            stop = round(lvl - VOLEV_ATR_MULT * float(atr[-1]), 2)
            out.update(buy_level=round(lvl, 2), dist_to_level_pct=round((last_close / lvl - 1) * 100, 2),
                       stop=stop, risk_pct=round((lvl - stop) / lvl * 100, 2),
                       target_1r=round(lvl + (lvl - stop), 2))
        else:
            u, entry, lvl, st = trig
            stop = round(st, 2)
            trig_date = (pd.Timestamp(dates[u]).date() if u < n else pd.Timestamp(forming.index[-1]).date())
            out.update(stop=stop, trigger_date=str(trig_date), buy_level=round(lvl, 2), entry=round(entry, 2),
                       sessions_since_trigger=(int(n - 1 - u) + (1 if has_forming else 0)) if u < n else 0,
                       risk_pct=round((entry - stop) / entry * 100, 2),
                       target_1r=round(entry + (entry - stop), 2),
                       dist_to_level_pct=round((last_close / lvl - 1) * 100, 2))
        return out
    return None


BASE_WINDOW = 15
BASE_EMA_SPAN = 21
BASE_ATR_MULT = 1.5
BASE_MIN_DEPTH, BASE_MAX_DEPTH = 0.12, 0.35
BASE_MIN_SESSIONS = 30
BASE_MIN_ADR = 4.0
# Base pullback v2 (research Dec 2026): a quick pullback (the touch within 5 sessions of the latest high), up-day
# volume above down-day volume over 50 days, buy at the close of a touch day that closes back above the 21 EMA,
# stop 2 ATR, sell half at +1R and let the rest ride to a daily close below the 50 EMA.
V2_MAX_DAYS = 5
V2_ATR_MULT = 2.0
V2_MIN_UDR = 1.0
# "Options-grade" v2 signals (call-options research, Dec 2026): the stock is calm (20-day realized vol below the top
# third of its 1-year range) AND the setup is strong: a reclaim day with a range >= 1 ATR closing >= 7% above the
# 50 EMA, or 2 of 3 of (an earnings-like gap in the last 60 sessions, a 25%+ base, entry >= 7% above the 50 EMA).
OPT_MAX_RV_RANK = 66.7
OPT_MIN_RANGE_ATR = 1.0
OPT_MIN_EXT50 = 7.0
OPT_GAP_SESSIONS = 60
OPT_MIN_DEPTH = 25.0
OPT_DTE, OPT_DELTA, OPT_SELL_DTE = 60, 0.70, 21   # suggested call: ~60 DTE monthly, ~0.70 delta, close at 21 DTE
OPT_IV_FACTOR = 1.15                                # IV estimate = 1.15 x average of 20- and 60-day realized vol


def _third_friday(y: int, m: int) -> dt.date:
    d = dt.date(y, m, 15)
    return d + dt.timedelta(days=(4 - d.weekday()) % 7)


def _strike_step(px: float) -> float:
    return 0.5 if px < 25 else 1.0 if px < 50 else 2.5 if px < 200 else 5.0 if px < 500 else 10.0


def call_plan(price: float, iv: float, day: dt.date, rate: float = 0.04) -> Dict[str, Any]:
    """A suggested ~``OPT_DTE`` monthly call near ``OPT_DELTA`` (Black-Scholes with ``iv``), and when to sell it."""
    from statistics import NormalDist
    y, m = day.year, day.month
    exp = _third_friday(y, m)
    while (exp - day).days < OPT_DTE - 10:
        m = m % 12 + 1
        y += 1 if m == 1 else 0
        exp = _third_friday(y, m)
    t = (exp - day).days / 365.0
    nd = NormalDist()
    d1 = nd.inv_cdf(OPT_DELTA)
    k = price * float(np.exp(-(d1 * iv * np.sqrt(t) - (rate + iv * iv / 2) * t)))
    step = _strike_step(price)
    k = round(k / step) * step
    d1k = (np.log(price / k) + (rate + iv * iv / 2) * t) / (iv * np.sqrt(t))
    prem = price * nd.cdf(d1k) - k * float(np.exp(-rate * t)) * nd.cdf(d1k - iv * np.sqrt(t))
    return {"call_expiry": exp.isoformat(), "call_dte": (exp - day).days, "call_strike": round(k, 2),
            "call_delta": round(nd.cdf(d1k), 2), "call_iv_est": round(iv * 100, 1), "call_premium_est": round(prem, 2),
            "call_sell_by": (exp - dt.timedelta(days=OPT_SELL_DTE)).isoformat()}
# Base pullback v1 (research Dec 2026, replaces the earlier v1): a deeper base (25-60%), the 9 EMA at least 2.4% above
# the 21 EMA the day before the touch (a strong push into the pullback), stop 3 ATR below; once the trade is up
# 1.5 ATR the stop rises to entry + 0.375 ATR; exit after two daily closes in a row below the 50 EMA.
V1_MIN_DEPTH, V1_MAX_DEPTH = 0.25, 0.60
V1_MIN_SPREAD = 2.4       # (9 EMA / 21 EMA - 1) in %, the day before the touch
V1_ATR_MULT = 3.0
V1_LOCK_AT_ATR = 1.5      # profit (in ATRs) that moves the stop up
V1_LOCK_STOP_ATR = 0.375  # where it moves to (ATRs above the entry)


def _up_down_volume(c: np.ndarray, v: np.ndarray, days: int = 50) -> np.ndarray:
    """Volume on up days / volume on down days over ``days`` sessions."""
    up = np.r_[False, c[1:] > c[:-1]]
    upv = pd.Series(np.where(up, v, 0.0)).rolling(days).sum()
    dnv = pd.Series(np.where(~up, v, 0.0)).rolling(days).sum()
    with np.errstate(divide="ignore", invalid="ignore"):
        return (upv / dnv).to_numpy()


def _adr_pct(h: np.ndarray, l: np.ndarray, days: int = 20) -> np.ndarray:
    """Average daily range in %: the mean of (high / low - 1) over ``days`` sessions."""
    with np.errstate(divide="ignore", invalid="ignore"):
        return (pd.Series(h / l - 1.0).rolling(days).mean() * 100.0).to_numpy()


def scan_base_v2_symbol(daily: Optional[pd.DataFrame], symbol: str, now: dt.datetime,
                        cfg: Dict[str, Any] = CONFIG) -> Optional[Dict[str, Any]]:
    """Base pullback v2 setup (WATCH / IN_ZONE / TOUCHING / TRIGGERED), or None. See ``V2_MAX_DAYS``."""
    return scan_base_symbol(daily, symbol, now, cfg, v2=True)


def scan_base_symbol(daily: Optional[pd.DataFrame], symbol: str, now: dt.datetime,
                     cfg: Dict[str, Any] = CONFIG, v2: bool = False) -> Optional[Dict[str, Any]]:
    """Return the stock's live base-pullback setup (WATCH or TRIGGERED), or None.

    v1: a 25-60% deep base; the touch only counts when the 9 EMA was ``V1_MIN_SPREAD``% or more above the 21 EMA the
    day before (otherwise the setup is skipped); stop ``V1_ATR_MULT`` ATR below the buy level, with a profit lock
    (``lock_atr``) and a two-close 50 EMA exit handled by the trade ledger.

    ``v2``: only touches within ``V2_MAX_DAYS`` of the latest high count, the touch day must close back at/above the
    21 EMA (bought at that close; while the day is still forming the status is TOUCHING), the stock's 50-day up/down
    volume must be above ``V2_MIN_UDR``, and the stop is ``V2_ATR_MULT`` ATR below the entry."""
    if daily is None or len(daily) < 220:
        return None
    df = daily.sort_index()
    closed = drop_open_bar(df, "1d", now=now, cfg=cfg)
    forming = df.iloc[len(closed):] if len(closed) < len(df) else None
    has_forming = forming is not None and len(forming) > 0
    n = len(closed)
    if n < 220:
        return None
    o, h, l, c = (closed[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    cs = closed["close"].astype(float)
    e9 = cs.ewm(span=9, adjust=False).mean().to_numpy()
    e21 = cs.ewm(span=BASE_EMA_SPAN, adjust=False).mean().to_numpy()
    e50 = cs.ewm(span=50, adjust=False).mean().to_numpy()
    e200 = cs.ewm(span=200, adjust=False).mean().to_numpy()
    prev_c = np.r_[np.nan, c[:-1]]
    tr = np.nanmax(np.vstack([h - l, np.abs(h - prev_c), np.abs(l - prev_c)]), axis=0)
    atr = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy()
    hh20 = pd.Series(h).rolling(20).max().to_numpy()
    adr = _adr_pct(h, l)
    udr = _up_down_volume(c, closed["volume"].to_numpy(float)) if v2 else None
    dates = closed.index

    def _options_grade(state, trig, n, has_forming, forming, info) -> Dict[str, Any]:
        """Options-grade checks for a v2 setup (see ``OPT_MAX_RV_RANK``); the full grade needs a touch day."""
        lr = np.r_[np.nan, np.diff(np.log(c))]
        rv20 = pd.Series(lr).rolling(20).std() * np.sqrt(252) * 100
        rv60 = pd.Series(lr).rolling(60).std() * np.sqrt(252) * 100
        lo, hi_ = rv20.rolling(252).min(), rv20.rolling(252).max()
        rank = ((rv20 - lo) / (hi_ - lo) * 100).to_numpy()
        vol = closed["volume"].to_numpy(float)
        av50 = pd.Series(vol).shift(1).rolling(50).mean().to_numpy()
        gap = np.r_[np.nan, o[1:] / c[:-1] - 1]
        eg = np.flatnonzero((np.abs(gap) >= 0.04) & (vol >= 2 * av50))
        touch = state in ("TRIGGERED", "TOUCHING")
        u = trig[0] if touch else n
        ref = u if u < n else n - 1               # the touch day's close (or the latest close while forming)
        p = u - 1                                 # the day before the touch
        rv_rank = float(rank[ref]) if np.isfinite(rank[ref]) else None
        out: Dict[str, Any] = {"rv_rank": round(rv_rank, 1) if rv_rank is not None else None,
                               "rv_calm": bool(rv_rank is not None and rv_rank < OPT_MAX_RV_RANK)}
        if not touch:
            return out
        if u < n:
            rng = float(h[u] - l[u])
        else:
            fb = forming.iloc[-1]
            rng = float(fb["high"]) - float(fb["low"])
        entry = float(trig[1])
        rng_atr = rng / float(atr[p])
        ext50 = (entry / float(e50[p]) - 1) * 100
        prior = eg[eg <= p]
        since_gap = int(p - prior[-1]) if len(prior) else None
        strong = rng_atr >= OPT_MIN_RANGE_ATR and ext50 >= OPT_MIN_EXT50
        two_of_three = sum([since_gap is not None and since_gap <= OPT_GAP_SESSIONS,
                            float(info["base_depth_pct"]) >= OPT_MIN_DEPTH, ext50 >= OPT_MIN_EXT50]) >= 2
        grade = bool(out["rv_calm"] and (strong or two_of_three))
        out.update(range_atr=round(rng_atr, 2), ext50_pct=round(ext50, 2), since_gap=since_gap,
                   strong_reclaim=bool(strong), two_of_three=bool(two_of_three), options_grade=grade)
        if grade:
            iv = OPT_IV_FACTOR * float(np.nanmean([rv20.iloc[ref], rv60.iloc[ref]])) / 100
            day = pd.Timestamp(dates[u] if u < n else forming.index[-1]).date()
            out.update(call_plan(entry, max(iv, 0.15), day))
        return out

    def spread(i: int) -> float:
        return (float(e9[i]) / float(e21[i]) - 1.0) * 100.0

    def base_at(t: int) -> Optional[Dict[str, Any]]:
        if t < 160 or not (h[t] >= hh20[t] and c[t] > e50[t] > e200[t]):
            return None
        ip = t - 150 + int(np.argmax(h[t - 150:t - 25]))
        peak = float(h[ip])
        low = float(np.min(l[ip:t]))
        depth = (peak - low) / peak
        dmin, dmax = (BASE_MIN_DEPTH, BASE_MAX_DEPTH) if v2 else (V1_MIN_DEPTH, V1_MAX_DEPTH)
        if dmin <= depth <= dmax and t - ip >= BASE_MIN_SESSIONS and 0.95 * peak <= h[t] <= 1.10 * peak:
            return {"base_peak": round(peak, 2), "base_low": round(low, 2), "base_depth_pct": round(depth * 100, 1),
                    "base_weeks": round((t - ip) / 5.0, 1), "peak_date": str(pd.Timestamp(dates[ip]).date())}
        return None

    for t in range(n - 1, max(160, n - 45) - 1, -1):  # most recent arm day first
        info = base_at(t)
        if info is None:
            continue
        last_high, hi = t, float(h[t])
        state, trig = "WATCH", None
        for u in range(t + 1, n):
            if u - last_high > BASE_WINDOW:
                state = "EXPIRED"
                break
            if h[u] > hi:
                last_high, hi = u, float(h[u])
                continue
            lvl = float(e21[u - 1])
            if l[u] <= lvl and not v2:
                if spread(u - 1) < V1_MIN_SPREAD:
                    state = "FILTERED"  # a slow drift into the EMA: skip this setup
                else:
                    state, trig = "TRIGGERED", (u, min(float(o[u]), lvl), lvl, lvl - V1_ATR_MULT * float(atr[u - 1]))
                break
            if l[u] <= lvl and c[u] >= lvl:  # v2: a touch that closes back above the EMA
                if u - last_high > V2_MAX_DAYS:
                    state = "EXPIRED"  # too slow a pullback
                else:
                    state, trig = "TRIGGERED", (u, float(c[u]), lvl, float(c[u]) - V2_ATR_MULT * float(atr[u - 1]))
                break
            if c[u] < e50[u]:
                state = "CANCELLED"
                break
        if state == "WATCH" and n - last_high > BASE_WINDOW:
            state = "EXPIRED"
        if state == "WATCH" and has_forming:
            fb = forming.iloc[-1]
            lvl = float(e21[-1])
            if float(fb["high"]) > hi:
                last_high, hi = n, float(fb["high"])
            elif float(fb["low"]) <= lvl and not v2:
                if spread(n - 1) < V1_MIN_SPREAD:
                    state = "FILTERED"
                else:
                    state = "TRIGGERED"
                    trig = (n, min(float(fb["open"]), lvl), lvl, lvl - V1_ATR_MULT * float(atr[-1]))
            elif float(fb["low"]) <= lvl and n - last_high <= V2_MAX_DAYS:
                # v2: touching today; it triggers only if the day closes at/above the EMA (bought at that close).
                fc = float(fb["close"])
                state, trig = "TOUCHING", (n, fc, lvl, fc - V2_ATR_MULT * float(atr[-1]))
        if v2 and state == "WATCH" and n - last_high > V2_MAX_DAYS:
            return None  # the next touch would come too long after the high (a new high re-arms it)
        if state not in ("WATCH", "TRIGGERED", "TOUCHING"):
            return None
        # ADR% as of the day before the buy (or the latest closed day while waiting).
        adr_now = float(adr[trig[0] - 1]) if state == "TRIGGERED" else float(adr[-1])
        if not np.isfinite(adr_now) or adr_now < BASE_MIN_ADR:
            return None
        udr_now = None
        if v2:
            udr_now = float(udr[trig[0] - 1]) if state in ("TRIGGERED", "TOUCHING") else float(udr[-1])
            if not np.isfinite(udr_now) or udr_now <= V2_MIN_UDR:
                return None
        last_close = float(forming["close"].iloc[-1]) if has_forming else float(c[-1])
        if state == "WATCH" and float(e21[-1]) <= last_close <= float(e9[-1]):
            state = "IN_ZONE"  # between the 21 and 9 EMA: the buy level (21 EMA) is close
        hi_idx_date = dates[last_high] if last_high < n else forming.index[-1]
        out = dict(info, symbol=symbol, kind="BASE2" if v2 else "BASE", status=state, last_close=round(last_close, 2),
                   local_high=round(hi, 2), high_date=str(pd.Timestamp(hi_idx_date).date()),
                   ema9=round(float(e9[-1]), 2), adr_pct=round(adr_now, 2))
        if v2:
            out["udr"] = round(udr_now, 2)
            out.update(_options_grade(state, trig, n, has_forming, forming, info))
        else:
            ref = trig[0] - 1 if state == "TRIGGERED" else n - 1  # the day before the touch (or the latest day)
            lock_atr = float(atr[ref])
            out.update(spread_pct=round(spread(ref), 2), spread_ok=bool(spread(ref) >= V1_MIN_SPREAD),
                       lock_atr=round(lock_atr, 4))
        if state in ("WATCH", "IN_ZONE"):
            lvl = float(e21[-1])
            stop = round(lvl - (V2_ATR_MULT if v2 else V1_ATR_MULT) * float(atr[-1]), 2)
            used = (n - 1 - last_high) + (1 if has_forming and last_high < n else 0)
            left = (V2_MAX_DAYS if last_high == n else V2_MAX_DAYS + 1 - (n - last_high)) if v2 else BASE_WINDOW - used
            out.update(buy_level=round(lvl, 2), stop=stop, risk_pct=round((lvl - stop) / lvl * 100, 2),
                       target_2r=round(lvl + 2 * (lvl - stop), 2), sessions_left=int(max(0, left)),
                       dist_to_level_pct=round((last_close / lvl - 1) * 100, 2))
            if v2:
                out["target_1r"] = round(lvl + (lvl - stop), 2)
            else:
                out.update(lock_at=round(lvl + V1_LOCK_AT_ATR * lock_atr, 2),
                           lock_stop=round(lvl + V1_LOCK_STOP_ATR * lock_atr, 2))
        elif state == "TOUCHING":
            _, est, lvl, stop = trig
            out.update(buy_level=round(lvl, 2), entry=round(est, 2), stop=round(stop, 2),
                       holding_above=bool(est >= lvl), days_to_touch=int(n - last_high),
                       risk_pct=round((est - stop) / est * 100, 2), target_1r=round(est + (est - stop), 2),
                       target_2r=round(est + 2 * (est - stop), 2), sessions_left=0,
                       dist_to_level_pct=round((last_close / lvl - 1) * 100, 2))
        else:
            u, entry, lvl, stop = trig
            stop = round(stop, 2)
            trig_date = pd.Timestamp(dates[u]).date() if u < n else pd.Timestamp(forming.index[-1]).date()
            out.update(trigger_date=str(trig_date), buy_level=round(lvl, 2), entry=round(entry, 2), stop=stop,
                       sessions_since_trigger=(int(n - 1 - u) + (1 if has_forming else 0)) if u < n else 0,
                       risk_pct=round((entry - stop) / entry * 100, 2),
                       target_2r=round(entry + 2 * (entry - stop), 2), sessions_left=0,
                       dist_to_level_pct=round((last_close / lvl - 1) * 100, 2))
            if v2:
                out.update(target_1r=round(entry + (entry - stop), 2), days_to_touch=int(u - last_high))
            else:
                out.update(lock_at=round(entry + V1_LOCK_AT_ATR * lock_atr, 2),
                           lock_stop=round(entry + V1_LOCK_STOP_ATR * lock_atr, 2))
        return out
    return None

# ---- Base cup detector (cup-shaped base with a higher-highs / higher-lows right side) ----
CUP_WINDOWS = (60, 90, 130, 180, 250, 350, 500)
CUP_MIN_DEPTH, CUP_MAX_DEPTH = 0.15, 0.65
CUP_MIN_AGE = 25          # sessions from the rim (5 weeks)
CUP_MIN_RIGHT = 9         # sessions from the cup low
CUP_NEAR_BELOW, CUP_NEAR_ABOVE = 0.10, 0.05
CUP_BREAKOUT_WINDOW = 20  # sessions after the cup is found to break above the rim
CUP_MAX_GAP = 1.05        # a breakout that opens more than 5% above the rim is skipped
CUP_LOOKBACK_DAYS = 760   # calendar days of daily bars (about 520 sessions) for the longest window
CUP_RECENT = 60           # sessions searched for a cup
# v2 (research Dec 2026): only cups 25%+ deep in stocks whose relative-strength rank is 70+; half off at +1R.
CUP_V2_MIN_DEPTH = 0.25
CUP_MIN_RS = 70.0
CUP_QUIET_VOL = 0.9       # "quiet before breakout": 10-session volume before the breakout under 0.9x its 50-day avg


def rs_score(close: pd.Series) -> Optional[float]:
    """IBD-style relative strength score: 40% of the 3-month return plus 20% each of the 6, 9 and 12-month returns."""
    c = close.dropna().astype(float).to_numpy()
    if len(c) < 253 or c[-253] <= 0:
        return None
    r = lambda k: c[-1] / c[-1 - k] - 1.0  # noqa: E731
    return float(0.4 * r(63) + 0.2 * r(126) + 0.2 * r(189) + 0.2 * r(252))


def rs_ranks(provider: Any, symbols: Iterable[str], now: dt.datetime, lookback_days: int = CUP_LOOKBACK_DAYS,
             cfg: Dict[str, Any] = CONFIG) -> Dict[str, float]:
    """Percentile rank (0-100) of each stock's ``rs_score`` across ``symbols``, from closed daily bars."""
    scores: Dict[str, float] = {}
    for sym in symbols:
        try:
            df = provider.fetch_ohlcv(sym, "1d", lookback_days=lookback_days, refresh_cache=False)
            if df is None or df.empty:
                continue
            sc = rs_score(drop_open_bar(df.sort_index(), "1d", now=now, cfg=cfg)["close"])
        except Exception:
            continue
        if sc is not None and np.isfinite(sc):
            scores[sym] = sc
    if not scores:
        return {}
    ser = pd.Series(scores).rank(pct=True) * 100.0
    return {k: round(float(v), 1) for k, v in ser.items()}


def cup_at(h: np.ndarray, l: np.ndarray, c: np.ndarray, e50: np.ndarray, t: int) -> Optional[Dict[str, Any]]:
    """The biggest valid cup ending at day ``t``, or None.

    For each window W: rim = highest high in [t-W, t-10]; cup low = lowest low after it. Valid when the depth is
    15-65%, the rim is 25+ sessions back and the low 9+, the right side (low to t) split in thirds makes a higher low
    and a higher high in each third, and the close is 10% below to 5% above the rim and above the 50 EMA.
    """
    best = None
    for w in CUP_WINDOWS:
        w0 = t - w
        if w0 < 0:
            break
        ir = w0 + int(np.argmax(h[w0:t - 9]))
        rim = float(h[ir])
        il = ir + int(np.argmin(l[ir:t + 1]))
        low = float(l[il])
        depth = (rim - low) / rim
        if not (CUP_MIN_DEPTH <= depth <= CUP_MAX_DEPTH and t - ir >= CUP_MIN_AGE and t - il >= CUP_MIN_RIGHT):
            continue
        if not (rim * (1 - CUP_NEAR_BELOW) <= c[t] <= rim * (1 + CUP_NEAR_ABOVE) and c[t] > e50[t]):
            continue
        edges = np.linspace(il + 1, t + 1, 4).astype(int)
        parts = [(float(l[x:y].min()), float(h[x:y].max())) for x, y in zip(edges[:-1], edges[1:])]
        if not (low < parts[0][0] < parts[1][0] < parts[2][0] and parts[0][1] < parts[1][1] < parts[2][1]):
            continue
        best = {"rim_idx": ir, "rim": rim, "low_idx": il, "low": low, "depth": depth}
    return best


def scan_cup_symbol(daily: Optional[pd.DataFrame], symbol: str, now: dt.datetime,
                    cfg: Dict[str, Any] = CONFIG, rs_rank: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Return the stock's live cup setup, or None.

    Stages: NEAR_RIM (cup found, waiting for a break above the rim), BROKE_OUT / IN_ZONE (above the rim, waiting for
    the first pullback to the daily 21 EMA; IN_ZONE when price is between the 21 and 9 EMA) and TRIGGERED (that
    touch). v2: only cups ``CUP_V2_MIN_DEPTH`` deep or more, and (when ``rs_rank`` is given, as the site export does)
    only stocks ranked ``CUP_MIN_RS`` or higher. The trade: ATR stop, half off at +1R, the rest exits on a daily close
    below the 50 EMA. ``quiet`` flags a breakout that came after quiet volume (``CUP_QUIET_VOL``).
    """
    if rs_rank is not None and rs_rank < CUP_MIN_RS:
        return None
    if daily is None or len(daily) < 120:
        return None
    df = daily.sort_index()
    closed = drop_open_bar(df, "1d", now=now, cfg=cfg)
    forming = df.iloc[len(closed):] if len(closed) < len(df) else None
    has_forming = forming is not None and len(forming) > 0
    n = len(closed)
    if n < 120:
        return None
    o, h, l, c = (closed[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    cs = closed["close"].astype(float)
    e9 = cs.ewm(span=9, adjust=False).mean().to_numpy()
    e21 = cs.ewm(span=BASE_EMA_SPAN, adjust=False).mean().to_numpy()
    e50 = cs.ewm(span=50, adjust=False).mean().to_numpy()
    prev_c = np.r_[np.nan, c[:-1]]
    tr = np.nanmax(np.vstack([h - l, np.abs(h - prev_c), np.abs(l - prev_c)]), axis=0)
    atr = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy()
    adr = _adr_pct(h, l)
    dates = closed.index
    hh = pd.Series(h).rolling(51).max().shift(10).to_numpy()  # quick filter: close near the recent highs

    # First day each distinct cup (by rim) was found in the recent window; the latest cup wins.
    first_seen: Dict[int, Tuple[int, Dict[str, Any]]] = {}
    for t in range(max(70, n - CUP_RECENT), n):
        if not (c[t] > e50[t] and np.isfinite(hh[t]) and c[t] >= 0.9 * hh[t]):
            continue
        cup = cup_at(h, l, c, e50, t)
        if cup is not None and cup["depth"] >= CUP_V2_MIN_DEPTH and cup["rim_idx"] not in first_seen:
            first_seen[cup["rim_idx"]] = (t, cup)
    if not first_seen:
        return None
    t0, cup = max(first_seen.values(), key=lambda x: x[0])
    rim = cup["rim"]

    state, trig, bo = "NEAR_RIM", None, None
    for u in range(t0 + 1, n):
        if h[u] > rim:
            bo = u
            break
        if u - t0 >= CUP_BREAKOUT_WINDOW or c[u] < e50[u]:
            return None
    last_high = hi = None
    if bo is None:
        if n - 1 - t0 >= CUP_BREAKOUT_WINDOW:
            return None
        if has_forming and float(forming["high"].iloc[-1]) > rim:
            if float(forming["open"].iloc[-1]) > rim * CUP_MAX_GAP:
                return None
            state, last_high, hi = "BROKE_OUT", n, float(forming["high"].iloc[-1])
    else:
        if max(float(o[bo]), rim) > rim * CUP_MAX_GAP:
            return None
        state, last_high, hi = "BROKE_OUT", bo, float(h[bo])
        for v in range(bo + 1, n):
            if v - last_high > BASE_WINDOW:
                return None
            if h[v] > hi:
                last_high, hi = v, float(h[v])
                continue
            lvl = float(e21[v - 1])
            if l[v] <= lvl:
                state, trig = "TRIGGERED", (v, min(float(o[v]), lvl), lvl, lvl - BASE_ATR_MULT * float(atr[v - 1]))
                break
            if c[v] < e50[v]:
                return None
        if state == "BROKE_OUT" and n - last_high > BASE_WINDOW:
            return None
        if state == "BROKE_OUT" and has_forming:
            fb = forming.iloc[-1]
            lvl = float(e21[-1])
            if float(fb["high"]) > hi:
                last_high, hi = n, float(fb["high"])
            elif float(fb["low"]) <= lvl:
                state, trig = "TRIGGERED", (n, min(float(fb["open"]), lvl), lvl, lvl - BASE_ATR_MULT * float(atr[-1]))

    adr_now = float(adr[trig[0] - 1]) if state == "TRIGGERED" else float(adr[-1])
    if not np.isfinite(adr_now) or adr_now < BASE_MIN_ADR:
        return None
    last_close = float(forming["close"].iloc[-1]) if has_forming else float(c[-1])
    if state == "BROKE_OUT" and float(e21[-1]) <= last_close <= float(e9[-1]):
        state = "IN_ZONE"
    ir, il = cup["rim_idx"], cup["low_idx"]
    day = lambda i: str(pd.Timestamp(dates[i] if i < n else forming.index[-1]).date())  # noqa: E731
    out = {"symbol": symbol, "kind": "CUP", "status": state, "last_close": round(last_close, 2),
           "rim": round(rim, 2), "rim_date": day(ir), "cup_low": round(cup["low"], 2), "cup_low_date": day(il),
           "cup_depth_pct": round(cup["depth"] * 100, 1), "cup_weeks": round((t0 - ir) / 5.0, 1),
           "found_date": day(t0), "breakout_date": day(last_high if bo is None else bo) if state != "NEAR_RIM" else None,
           "dist_to_rim_pct": round((last_close / rim - 1) * 100, 2), "ema9": round(float(e9[-1]), 2),
           "adr_pct": round(adr_now, 2), "rs_rank": rs_rank}
    # Volume in the 10 sessions before the breakout (or the latest 10 while waiting) vs the 50 sessions before that.
    vol = closed["volume"].to_numpy(float)
    b = n if state == "NEAR_RIM" else (bo if bo is not None else n)
    if b >= 50:
        base_v = float(np.mean(vol[b - 50:b]))
        vx = float(np.mean(vol[b - 10:b])) / base_v if base_v > 0 else None
        out["pre_breakout_vol_x"] = round(vx, 2) if vx is not None else None
        out["quiet"] = bool(vx is not None and vx < CUP_QUIET_VOL)
    if state == "TRIGGERED":
        u, entry, lvl, stop = trig
        stop = round(stop, 2)
        out.update(trigger_date=day(u), buy_level=round(lvl, 2), entry=round(entry, 2), stop=stop,
                   sessions_since_trigger=(int(n - 1 - u) + (1 if has_forming else 0)) if u < n else 0,
                   risk_pct=round((entry - stop) / entry * 100, 2), target_2r=round(entry + 2 * (entry - stop), 2),
                   target_1r=round(entry + (entry - stop), 2),
                   sessions_left=0, dist_to_level_pct=round((last_close / lvl - 1) * 100, 2))
    else:
        lvl = float(e21[-1])
        stop = round(lvl - BASE_ATR_MULT * float(atr[-1]), 2)
        if state == "NEAR_RIM":
            left = CUP_BREAKOUT_WINDOW - (n - 1 - t0) - (1 if has_forming else 0)
        else:
            left = BASE_WINDOW - ((n - 1 - last_high) + (1 if has_forming and last_high < n else 0))
        out.update(buy_level=round(lvl, 2), stop=stop, risk_pct=round((lvl - stop) / lvl * 100, 2),
                   target_2r=round(lvl + 2 * (lvl - stop), 2), target_1r=round(lvl + (lvl - stop), 2),
                   sessions_left=int(max(0, left)), dist_to_level_pct=round((last_close / lvl - 1) * 100, 2))
    return out


def scan(provider: Any, symbols: Iterable[str], now: dt.datetime, lookback_days: int = 500,
         cfg: Dict[str, Any] = CONFIG, scanner: Any = None) -> List[Dict[str, Any]]:
    """Run ``scanner`` (default: the volume-event scan) over ``symbols`` using cached daily bars."""
    scanner = scanner or scan_symbol
    rows: List[Dict[str, Any]] = []
    for sym in symbols:
        try:
            df = provider.fetch_ohlcv(sym, "1d", lookback_days=lookback_days, refresh_cache=False)
            r = scanner(df, sym, now, cfg)
        except Exception as exc:
            log.debug("Pullback scan skipped %s: %s", sym, exc)
            continue
        if r is None:
            continue
        # Older triggers live on in the pullback trades ledger. Fresh triggers that already lost the stop are kept
        # (so the ledger records them) but flagged, and the site lists only intact setups.
        if r["status"] == "TRIGGERED" and r["sessions_since_trigger"] > REGISTER_MAX_AGE_SESSIONS:
            continue
        r["below_stop"] = bool(r["last_close"] < r["stop"])
        rows.append(r)
    order = {"TRIGGERED": 0, "TOUCHING": 0.5, "IN_ZONE": 1, "BROKE_OUT": 2, "WATCH": 3, "NEAR_RIM": 4}
    rows.sort(key=lambda r: (order.get(r["status"], 3), r.get("sessions_since_trigger", 0),
                             abs(r.get("dist_to_level_pct") or 0), r["symbol"]))
    return rows


def update_pullback_ledger(ledger_path: Path, setups: List[Dict[str, Any]], provider: Any,
                           lookback_map: Dict[str, int], now: dt.datetime, cfg: Dict[str, Any] = CONFIG,
                           meta: Optional[Dict[str, Dict[str, Any]]] = None, kind: str = "VOLEV") -> Dict[str, Any]:
    """Register recent triggered setups as trades (one active trade per stock), advance them, save, and summarise.

    ``kind`` is "VOLEV" (volume-event pullbacks), "BASE" (base pullbacks), "BASE2" (base pullback v2, bought at the
    trigger day's close) or "CUP" (base cup detector); each kind keeps its own ledger file.
    """
    ledger = tl.load_ledger(ledger_path)
    rows = []
    for s in setups:
        if s.get("status") != "TRIGGERED" or s.get("sessions_since_trigger", 99) > REGISTER_MAX_AGE_SESSIONS:
            continue
        row = {
            "symbol": s["symbol"], "timeframe": "1d", "timestamp": f"{s['trigger_date']} 00:00:00-05:00",
            "close": s["entry"], "breakout_level": s["buy_level"], "stop": s["stop"], "risk_pct": s["risk_pct"],
            "setup": {"VOLEV": "VOLUME_EVENT_PULLBACK", "BASE": "BASE_PULLBACK", "BASE2": "BASE_PULLBACK_V2",
                      "CUP": "CUP_PULLBACK"}[kind],
        }
        row.update({k: v for k, v in (meta or {}).get(s["symbol"], {}).items() if v is not None})
        rows.append((s, row))
    created = set(tl.register_triggers(ledger, [r for _, r in rows], now, cfg))
    by_sym = {s["symbol"]: s for s, _ in rows}
    for t in ledger["trades"]:
        if t["id"] in created:
            s = by_sym[t["symbol"]]
            t.update({"setup_kind": kind, "entry_level": s["buy_level"]})
            if kind != "BASE2":
                # The touch happens during the trigger session: walk that session's 1h bars from its open.
                # (BASE2 buys at the trigger day's close, which new_trade already set as trigger_close_et.)
                t["trigger_close_et"] = pd.Timestamp(f"{s['trigger_date']} 09:30", tz="America/New_York").isoformat()
            extra = {
                "VOLEV": ("event_date", "event_gain_pct", "event_vol_x", "event_low", "event_mid", "uptrend", "adr_pct",
                          "stop_kind", "down_up_vol"),
                "BASE": ("base_peak", "base_depth_pct", "base_weeks", "peak_date", "local_high", "high_date", "adr_pct",
                         "spread_pct", "lock_atr"),
                "BASE2": ("base_peak", "base_depth_pct", "base_weeks", "peak_date", "local_high", "high_date", "adr_pct",
                          "udr", "days_to_touch"),
                "CUP": ("rim", "rim_date", "cup_low", "cup_low_date", "cup_depth_pct", "cup_weeks", "breakout_date",
                        "adr_pct", "rs_rank", "pre_breakout_vol_x", "quiet"),
            }[kind]
            t.update({k: s.get(k) for k in extra})
    for trade in ledger["trades"]:
        if trade["status"] in tl.TERMINAL:
            continue
        try:
            bars = provider.fetch_ohlcv(trade["symbol"], "1h", lookback_days=int(lookback_map.get("1h", 180)),
                                        refresh_cache=False)
            # Base trades exit on a daily close below the 50 EMA, so they also need daily bars.
            daily = (provider.fetch_ohlcv(trade["symbol"], "1d", lookback_days=int(lookback_map.get("1d", 500)),
                                          refresh_cache=False) if trade.get("setup_kind") in ("BASE", "BASE2", "CUP") else None)
        except Exception as exc:
            log.debug("Pullback ledger: no bars for %s: %s", trade["symbol"], exc)
            continue
        tl.update_trade(trade, bars, now, cfg, trend_bars=daily)
    tl.save_ledger(ledger_path, ledger)
    return tl.ledger_view(ledger)
