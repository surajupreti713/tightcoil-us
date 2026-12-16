"""Volume-event pullback setup (daily bars), backtested in ``scripts/backtest_pullbacks.py``.

* Event day (a closed daily bar): volume >= 2x its prior 50-day average, close up >= 4% on the day and a close in
  the upper half of the day's range.
* Setup: for up to ``EVENT_WINDOW`` sessions after the event, wait for price to trade down to the 9 EMA (the
  previous day's value, so it is known before the session opens) while the event-day low holds.
* Trigger: the first touch. The buy is at that 9 EMA level (or the open, if the day opens below it).
* Stop: just under the event-day low. Target: 2R. Time exit: 20 sessions. No failed-breakout exit.

Triggered setups become trades in their own ledger (``pullbacks_ledger.json``), separate from breakout trades.
"""
from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

import trade_ledger as tl
from screener import CONFIG, drop_open_bar

log = logging.getLogger(__name__)

EVENT_VOL_MULT = 2.0
EVENT_MIN_GAIN = 0.04
EVENT_MIN_CLOSE_POS = 0.5
EVENT_WINDOW = 20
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


def scan_symbol(daily: Optional[pd.DataFrame], symbol: str, now: dt.datetime,
                cfg: Dict[str, Any] = CONFIG) -> Optional[Dict[str, Any]]:
    """Return the stock's live pullback setup (WATCH or TRIGGERED), or None.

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
    ema50 = c.ewm(span=50, adjust=False).mean().to_numpy()
    ema200 = c.ewm(span=200, adjust=False).mean().to_numpy()
    o, h, l, cl, v = (closed[k].to_numpy(float) for k in ("open", "high", "low", "close", "volume"))
    n = len(closed)
    events = np.flatnonzero(_event_mask(closed))
    events = events[events >= n - EVENT_WINDOW]
    if not len(events):
        return None
    avgv = pd.Series(v).shift(1).rolling(50).mean().to_numpy()
    dates = closed.index
    # Most recent event first: a newer event restarts the setup.
    for e in events[::-1]:
        ev_low = float(l[e])
        stop = round(ev_low * STOP_BUFFER, 2)
        base = {
            "symbol": symbol,
            "event_date": str(pd.Timestamp(dates[e]).date()),
            "event_gain_pct": round(float(cl[e] / cl[e - 1] - 1) * 100, 2),
            "event_vol_x": round(float(v[e] / avgv[e]), 2) if avgv[e] > 0 else None,
            "event_low": round(ev_low, 2),
            "stop": stop,
            "uptrend": bool(cl[e] > ema50[e] > ema200[e]),
        }
        state, trig = "WATCH", None
        for u in range(e + 1, n):
            if u - (e + 1) >= EVENT_WINDOW:
                state = "EXPIRED"
                break
            lvl = float(ema9[u - 1])
            if l[u] <= lvl:
                if lvl <= ev_low * STOP_BUFFER:
                    state = "BROKEN"
                else:
                    state, trig = "TRIGGERED", (u, min(float(o[u]), lvl), lvl)
                break
            if l[u] < ev_low:
                state = "BROKEN"
                break
        sessions_used = n - (e + 1)
        if state == "WATCH" and forming is not None and len(forming) and sessions_used < EVENT_WINDOW:
            fb = forming.iloc[-1]
            lvl = float(ema9[-1])
            if float(fb["low"]) <= lvl and lvl > ev_low * STOP_BUFFER:
                state = "TRIGGERED"
                trig = (n, min(float(fb["open"]), lvl), lvl)
            elif float(fb["low"]) < ev_low:
                state = "BROKEN"
        if state in ("EXPIRED", "BROKEN"):
            return None
        if state == "WATCH" and sessions_used >= EVENT_WINDOW:
            return None
        last_close = float(forming["close"].iloc[-1]) if forming is not None and len(forming) else float(cl[-1])
        out = dict(base, status=state, last_close=round(last_close, 2), days_since_event=int(n - e - 1),
                   sessions_left=int(max(0, EVENT_WINDOW - sessions_used)))
        if state == "WATCH":
            lvl = float(ema9[-1])
            out.update(buy_level=round(lvl, 2), dist_to_level_pct=round((last_close / lvl - 1) * 100, 2),
                       risk_pct=round((lvl - stop) / lvl * 100, 2),
                       target_2r=round(lvl + 2 * (lvl - stop), 2))
        else:
            u, entry, lvl = trig
            trig_date = (pd.Timestamp(dates[u]).date() if u < n else pd.Timestamp(forming.index[-1]).date())
            out.update(trigger_date=str(trig_date), buy_level=round(lvl, 2), entry=round(entry, 2),
                       sessions_since_trigger=(int(n - 1 - u) + (1 if forming is not None and len(forming) else 0))
                       if u < n else 0,
                       risk_pct=round((entry - stop) / entry * 100, 2),
                       target_2r=round(entry + 2 * (entry - stop), 2),
                       dist_to_level_pct=round((last_close / lvl - 1) * 100, 2))
        return out
    return None


def scan(provider: Any, symbols: Iterable[str], now: dt.datetime, lookback_days: int = 500,
         cfg: Dict[str, Any] = CONFIG) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for sym in symbols:
        try:
            df = provider.fetch_ohlcv(sym, "1d", lookback_days=lookback_days, refresh_cache=False)
            r = scan_symbol(df, sym, now, cfg)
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
    rows.sort(key=lambda r: (r["status"] != "TRIGGERED", r.get("sessions_since_trigger", 0),
                             abs(r.get("dist_to_level_pct") or 0), r["symbol"]))
    return rows


def update_pullback_ledger(ledger_path: Path, setups: List[Dict[str, Any]], provider: Any,
                           lookback_map: Dict[str, int], now: dt.datetime, cfg: Dict[str, Any] = CONFIG,
                           meta: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Register recent triggered setups as trades (one active trade per stock), advance them, save, and summarise."""
    ledger = tl.load_ledger(ledger_path)
    rows = []
    for s in setups:
        if s.get("status") != "TRIGGERED" or s.get("sessions_since_trigger", 99) > REGISTER_MAX_AGE_SESSIONS:
            continue
        row = {
            "symbol": s["symbol"], "timeframe": "1d", "timestamp": f"{s['trigger_date']} 00:00:00-05:00",
            "close": s["entry"], "breakout_level": s["buy_level"], "stop": s["stop"], "risk_pct": s["risk_pct"],
            "setup": "VOLUME_EVENT_PULLBACK",
        }
        row.update({k: v for k, v in (meta or {}).get(s["symbol"], {}).items() if v is not None})
        rows.append((s, row))
    created = set(tl.register_triggers(ledger, [r for _, r in rows], now, cfg))
    by_sym = {s["symbol"]: s for s, _ in rows}
    for t in ledger["trades"]:
        if t["id"] in created:
            s = by_sym[t["symbol"]]
            t.update({
                "setup_kind": "VOLEV",
                "entry_level": s["buy_level"],
                # The touch happens during the trigger session: walk that session's 1h bars from its open.
                "trigger_close_et": pd.Timestamp(f"{s['trigger_date']} 09:30", tz="America/New_York").isoformat(),
                "event_date": s["event_date"], "event_gain_pct": s["event_gain_pct"], "event_vol_x": s["event_vol_x"],
                "event_low": s["event_low"], "uptrend": s["uptrend"],
            })
    for trade in ledger["trades"]:
        if trade["status"] in tl.TERMINAL:
            continue
        try:
            bars = provider.fetch_ohlcv(trade["symbol"], "1h", lookback_days=int(lookback_map.get("1h", 180)),
                                        refresh_cache=False)
        except Exception as exc:
            log.debug("Pullback ledger: no 1h bars for %s: %s", trade["symbol"], exc)
            continue
        tl.update_trade(trade, bars, now, cfg)
    tl.save_ledger(ledger_path, ledger)
    return tl.ledger_view(ledger)
