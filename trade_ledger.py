"""Triggered-trade ledger for the GitHub Pages site.

Every breakout the site reports becomes (at most) one tracked trade per stock:

* The trade plan (breakout level, stop, signal close, readiness, volume, sector ...) is saved the moment the
  breakout first appears, so later re-computation can never move it.
* Entry is the open of the first 1h bar after the trigger bar closes (next hour for a 1H trigger, next session
  for 1D, next week for 1W), not the trigger bar's close.
* Risk R = entry - stop; target = entry + 2R.
* Each scan walks the closed 1h bars since entry and moves the trade through
  PENDING -> OPEN -> TARGET / STOPPED / FAILED / EXPIRED (or SKIPPED if it opens at/below the stop):
    - STOPPED: a bar trades at/below the stop (if stop and target are both touched in one bar, stop wins).
    - TARGET:  a bar trades at/above entry + 2R.
    - FAILED:  a session closes back below the breakout level (exit at that close).
    - EXPIRED: still open after ``max_sessions`` sessions (exit at that session's close).
* 1D and 1W trades use a trend exit instead: the coil-low stop stays as an intraday safety stop, but there is no
  2R target and no failed-breakout exit. A 1D trade ends when a day closes below the daily 21 EMA; a 1W trade
  when a week closes below the weekly 21 EMA (EMA_EXIT, exit at that close), or after ``TREND_MAX_SESSIONS``.
* A stock with a PENDING/OPEN trade never opens a second one; extra triggers (e.g. 1H and 1D) are attached to it.

The ledger lives in ``trades_ledger.json`` (committed by the workflow) and is only written by ``export_site.py``.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import statistics
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

import pandas as pd

from providers import is_trading_day, session_bounds, to_et
from screener import CONFIG, bar_close_dt, drop_open_bar, evaluate_latest_bar

log = logging.getLogger(__name__)

LEDGER_VERSION = 1
DEFAULT_MAX_SESSIONS = 20
TARGET_R = 2.0
TREND_MAX_SESSIONS = 120
WEEKLY_MAX_SESSIONS = TREND_MAX_SESSIONS
EMA_SPAN = 21
#: Exit rule per trigger timeframe: "breakout" = 2R target + failed-breakout + 20 sessions;
#: "daily_ema21" / "weekly_ema21" = trend exit on a daily / weekly close below that timeframe's 21 EMA.
EXIT_RULES = {"1h": "breakout", "1d": "daily_ema21", "1w": "weekly_ema21"}
#: Trend rule -> (bar timeframe the EMA is computed on, words used in exit reasons, EMA span).
#: "pullback_ema50" is the base-pullback exit: a daily close below the 50 EMA (plus the intraday ATR stop).
TREND_RULES = {"daily_ema21": ("1d", "Day", "daily", 21), "weekly_ema21": ("1w", "Week", "weekly", 21),
               "pullback_ema50": ("1d", "Day", "daily", 50),
               # Volume pullbacks (v2): half off at +1R, then the rest exits on a daily close below the 21 EMA.
               "pullback_half21": ("1d", "Day", "daily", 21),
               # Base pullbacks (v1, Dec 2026): exit after two daily closes in a row below the 50 EMA, plus a profit
               # lock: once the high reaches entry + LOCK_AT_ATR x ATR, the stop moves to entry + LOCK_STOP_ATR x ATR.
               "pullback_ema50x2": ("1d", "Day", "daily", 50)}
HALF21_MAX_SESSIONS = 60
LOCK_AT_ATR = 1.5
LOCK_STOP_ATR = 0.375
ACTIVE = ("PENDING", "OPEN")
CLOSED = ("TARGET", "STOPPED", "FAILED", "EXPIRED", "EMA_EXIT")
TERMINAL = CLOSED + ("SKIPPED",)
TF_ORDER = {"1h": 0, "1d": 1, "1w": 2}
#: Bump to make the ledger retry sector lookups for trades still marked "Other" (2 = bundled sector map).
SECTOR_CHECK_VERSION = 2


def _r2(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(float(v), 2)


def _iso(ts: Any) -> str:
    return pd.Timestamp(ts).isoformat()


def load_ledger(path: Path) -> Dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("trades"), list):
                return data
        except Exception as exc:  # pragma: no cover - corrupt file
            log.warning("Could not read %s (%s); starting a new ledger", path, exc)
    return {"version": LEDGER_VERSION, "trades": []}


def save_ledger(path: Path, ledger: Dict[str, Any]) -> None:
    ledger["version"] = LEDGER_VERSION
    path.write_text(json.dumps(ledger, indent=1), encoding="utf-8")


def _trigger_key(symbol: str, timeframe: str, timestamp: str) -> str:
    return f"{symbol}|{timeframe}|{pd.Timestamp(timestamp).isoformat()}"


def _trigger_close(timestamp: str, timeframe: str, cfg: Dict[str, Any]) -> pd.Timestamp:
    ts = pd.Timestamp(timestamp)
    ts = ts.tz_localize("America/New_York") if ts.tzinfo is None else ts.tz_convert("America/New_York")
    return pd.Timestamp(bar_close_dt(ts, timeframe, cfg))


def new_trade(row: Dict[str, Any], recorded_at: dt.datetime, cfg: Dict[str, Any] = CONFIG,
              backfilled: bool = False) -> Dict[str, Any]:
    """Create a trade from a breakout row (``export_site.eval_to_dict`` output, or a dict with the same keys)."""
    sym = str(row["symbol"]).upper()
    tf = str(row["timeframe"]).lower()
    ts = str(row["timestamp"])
    close_at = _trigger_close(ts, tf, cfg)
    trigger = {
        "timeframe": tf,
        "timestamp": pd.Timestamp(ts).isoformat(),
        "close": _r2(row.get("close")),
        "breakout_level": _r2(row.get("breakout_level")),
        "stop": _r2(row.get("stop")),
    }
    return {
        "id": f"{sym}-{tf}-{close_at.strftime('%Y%m%d%H%M')}",
        "symbol": sym,
        "status": "PENDING",
        "trigger_tf": tf,
        "trigger_ts": trigger["timestamp"],
        "trigger_close_et": close_at.isoformat(),
        "timeframes": [tf],
        "triggers": [trigger],
        "trigger_keys": [_trigger_key(sym, tf, ts)],
        # Plan saved at trigger time
        "signal_close": _r2(row.get("close")),
        "breakout_level": _r2(row.get("breakout_level")),
        "stop": _r2(row.get("stop")),
        "plan_risk_pct": _r2(row.get("risk_pct")),
        "readiness_score": row.get("readiness_score"),
        "quality_score": row.get("quality_score"),
        "rvol_ratio": _r2(row.get("rvol_ratio")),
        "vol_ratio": _r2(row.get("vol_ratio")),
        "coil_tag": row.get("coil_tag"),
        "coil_width_pct": _r2(row.get("coil_width_pct")),
        "setup": row.get("setup"),
        "sector": row.get("sector") or "Other",
        "universe": row.get("universe") or "US",
        "earnings_days": row.get("earnings_days"),
        "earnings_checked": row.get("earnings_checked"),
        "market_state": row.get("market_state"),
        "recorded_at": _iso(recorded_at),
        "backfilled": bool(backfilled),
        # Filled in by update_trade()
        "entry_time": None,
        "entry_price": None,
        "risk_per_share": None,
        "risk_pct": None,
        "target": None,
        "last_price": None,
        "last_time": None,
        "r_multiple": None,
        "pct_return": None,
        "mfe_r": None,
        "mae_r": None,
        "sessions_held": 0,
        "below_breakout": False,
        "exit_time": None,
        "exit_price": None,
        "exit_reason": None,
    }


def register_triggers(ledger: Dict[str, Any], rows: Iterable[Dict[str, Any]], now: dt.datetime,
                      cfg: Dict[str, Any] = CONFIG, backfilled: bool = False) -> List[str]:
    """Add breakout rows to the ledger (one active trade per stock). Returns ids of newly created trades."""
    trades: List[Dict[str, Any]] = ledger.setdefault("trades", [])
    seen_keys = {k for t in trades for k in t.get("trigger_keys", [])}
    rows_sorted = []
    for r in rows:
        try:
            rows_sorted.append((_trigger_close(str(r["timestamp"]), str(r["timeframe"]).lower(), cfg), r))
        except Exception:
            continue
    rows_sorted.sort(key=lambda x: (x[0], TF_ORDER.get(str(x[1]["timeframe"]).lower(), 9)))
    created: List[str] = []
    for close_at, r in rows_sorted:
        sym = str(r["symbol"]).upper()
        tf = str(r["timeframe"]).lower()
        key = _trigger_key(sym, tf, str(r["timestamp"]))
        if key in seen_keys or tf not in TF_ORDER:
            continue
        seen_keys.add(key)
        sym_trades = [t for t in trades if t["symbol"] == sym]
        active = next((t for t in sym_trades if t["status"] in ACTIVE), None)
        if active is not None:
            active["trigger_keys"].append(key)
            if tf not in active["timeframes"]:
                active["timeframes"].append(tf)
            active["triggers"].append({
                "timeframe": tf,
                "timestamp": pd.Timestamp(str(r["timestamp"])).isoformat(),
                "close": _r2(r.get("close")),
                "breakout_level": _r2(r.get("breakout_level")),
                "stop": _r2(r.get("stop")),
            })
            continue
        # A trigger whose bar closed before an earlier trade on this stock ended is not a new trade.
        last_exit = max((pd.Timestamp(bar_close_dt(pd.Timestamp(t["exit_time"]), "1h", cfg))
                         for t in sym_trades if t.get("exit_time")), default=None)
        if last_exit is not None and close_at <= last_exit:
            continue
        stop = r.get("stop")
        if stop is None or r.get("breakout_level") is None or float(stop) <= 0:
            continue
        trade = new_trade(r, now, cfg, backfilled=backfilled)
        trades.append(trade)
        created.append(trade["id"])
    return created


def _is_session_last_bar(ts: pd.Timestamp, cfg: Dict[str, Any]) -> bool:
    try:
        return bar_close_dt(ts, "1h", cfg) >= session_bounds(ts.date())[1]
    except Exception:
        return ts.hour >= 15


def _is_week_last_session(d: dt.date) -> bool:
    """True if ``d`` is the last trading day of its calendar week (Friday, or Thursday before a Friday holiday)."""
    nxt = d + dt.timedelta(days=1)
    while not is_trading_day(nxt):
        nxt += dt.timedelta(days=1)
    return nxt.isocalendar()[:2] != d.isocalendar()[:2]


def _ema_at(bars: Optional[pd.DataFrame], d: dt.date, period_close: float, tf: str,
            span: int = EMA_SPAN) -> Optional[float]:
    """21 EMA of the day (``tf='1d'``) or week (``tf='1w'``) containing ``d``, with ``period_close`` as its close.

    Uses only bars of earlier, closed periods plus ``period_close``, so it matches the scanner's
    ``close.ewm(span, adjust=False)`` without relying on whether the provider has finalised the current bar.
    """
    if bars is None or bars.empty or "close" not in bars:
        return None
    cutoff = d - dt.timedelta(days=d.weekday()) if tf == "1w" else d
    dates = pd.Index([pd.Timestamp(x).date() for x in bars.index])
    prior = bars["close"][dates < cutoff].dropna()
    if len(prior) < span:
        return None
    prev = float(prior.ewm(span=span, adjust=False).mean().iloc[-1])
    return prev + 2.0 / (span + 1.0) * (float(period_close) - prev)


def _weekly_ema_at(weekly: Optional[pd.DataFrame], d: dt.date, week_close: float,
                   span: int = EMA_SPAN) -> Optional[float]:
    return _ema_at(weekly, d, week_close, "1w", span)


def update_trade(trade: Dict[str, Any], bars_1h: Optional[pd.DataFrame], now: dt.datetime,
                 cfg: Dict[str, Any] = CONFIG, max_sessions: int = DEFAULT_MAX_SESSIONS,
                 weekly: Optional[pd.DataFrame] = None, trend_bars: Optional[pd.DataFrame] = None) -> Dict[str, Any]:
    """Advance one trade's lifecycle using closed 1h bars. Closed trades are frozen.

    1D / 1W trades (``EXIT_RULES``) use a 21 EMA trend exit and need daily / weekly ``trend_bars`` for it
    (``weekly`` is accepted as an alias for 1W trades).
    """
    if trade.get("status") in TERMINAL:
        return trade
    # Pullback trades (pullback_scan.py) buy intraday at the EMA touch, with no failed-breakout exit. Volume-event
    # pullbacks take a 2R target; base pullbacks ride until a daily close below the 50 EMA.
    kind = trade.get("setup_kind")
    rule = ("pullback_half21" if kind == "VOLEV" else "pullback_ema50x2" if kind == "BASE"
            else "pullback_ema50" if kind in ("BASE2", "CUP")
            else EXIT_RULES.get(str(trade.get("trigger_tf", "")).lower(), "breakout"))
    trend = rule in TREND_RULES
    if trend:
        max_sessions = HALF21_MAX_SESSIONS if rule == "pullback_half21" else TREND_MAX_SESSIONS
        ema_tf, period_word, tf_word, span = TREND_RULES[rule]
        ema_key = "ema21" if span == 21 else f"ema{span}"
        if trend_bars is None and ema_tf == "1w":
            trend_bars = weekly
        trade.pop("weekly_ema21", None)
    trade["exit_rule"] = rule
    trade["max_sessions"] = max_sessions
    if bars_1h is None or bars_1h.empty:
        return trade
    df = drop_open_bar(bars_1h, "1h", now=now, cfg=cfg)
    trig_close = pd.Timestamp(trade["trigger_close_et"])
    df = df[df.index >= trig_close]
    if df.empty and trade.get("setup_kind") != "BASE2":
        trade["status"] = "PENDING"
        return trade

    stop = float(trade["stop"])
    brk = float(trade["breakout_level"])
    intraday_entry = False
    # Base pullback v2 buys at the trigger day's close (its trigger_close_et) and sells half at +1R.
    close_entry = kind == "BASE2"
    half_at_1r = kind in ("BASE2", "VOLEV", "CUP")
    ema_after_half = rule == "pullback_half21"  # the 21 EMA exit only applies once half is sold
    if close_entry and df.empty and float(trade["signal_close"]) > stop:
        entry = float(trade["signal_close"])
        risk = entry - stop
        trade.update({"status": "OPEN", "entry_time": _iso(trig_close), "entry_price": round(entry, 2),
                      "risk_per_share": round(risk, 4), "risk_pct": round(risk / entry * 100.0, 2), "target": None,
                      "last_price": round(entry, 2), "last_time": _iso(trig_close), "r_multiple": 0.0,
                      "pct_return": 0.0, "mfe_r": 0.0, "mae_r": 0.0, "sessions_held": 0, "below_ema": False,
                      "below_breakout": False})
        return trade
    if kind in ("VOLEV", "BASE", "CUP"):
        lvl = float(trade["entry_level"])
        trig_day = trig_close.date()
        session = df[[ts.date() == trig_day for ts in df.index]]
        touched = session[session["low"] <= lvl]
        if touched.empty:
            session_over = len(session) < len(df) or to_et(now) >= session_bounds(trig_day)[1]
            if session_over:
                trade.update({"status": "SKIPPED", "exit_time": _iso(df.index[0]), "exit_price": None,
                              "exit_reason": "Never traded down to the buy level", "risk_per_share": None, "target": None})
            else:
                trade["status"] = "PENDING"
            return trade
        df = df[df.index >= touched.index[0]]
        intraday_entry = True
    if df.empty:
        trade["status"] = "PENDING"
        return trade
    first = df.iloc[0]
    entry = float(first["open"]) if pd.notna(first["open"]) and float(first["open"]) > 0 else float(first["close"])
    if intraday_entry:
        entry = min(entry, lvl)
    if close_entry:
        entry = float(trade["signal_close"])
    trade["entry_time"] = _iso(trig_close) if close_entry else _iso(df.index[0])
    trade["entry_price"] = round(entry, 2)
    if entry <= stop:
        trade.update({
            "status": "SKIPPED", "exit_time": _iso(df.index[0]), "exit_price": round(entry, 2),
            "exit_reason": "Opened at/below stop - no entry", "risk_per_share": None, "target": None,
        })
        return trade

    risk = entry - stop
    target = float("inf") if trend else entry + TARGET_R * risk
    trade["risk_per_share"] = round(risk, 4)
    trade["risk_pct"] = round(risk / entry * 100.0, 2)
    trade["target"] = None if trend else round(target, 2)

    hi_max = entry
    lo_min = entry
    # Base v1: a profit lock (needs the ATR stored at registration) and a two-close EMA exit.
    two_closes = rule == "pullback_ema50x2"
    lock_atr = trade.get("lock_atr") if two_closes else None
    lock_at = entry + LOCK_AT_ATR * float(lock_atr) if lock_atr else None
    lock_stop = entry + LOCK_STOP_ATR * float(lock_atr) if lock_atr else None
    lock_day: Optional[dt.date] = None  # the session the lock level was reached; the new stop applies after it
    closes_below = 0
    sessions: List[dt.date] = []
    status, exit_px, exit_ts, reason = "OPEN", None, None, None
    part_px, part_ts = None, None
    for i, (ts, bar) in enumerate(df.iterrows()):
        d = ts.date()
        if not sessions or sessions[-1] != d:
            sessions.append(d)
        op, hi, lo, cl = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
        after_entry = i > 0 or close_entry  # the whole bar came after the buy
        if lock_day is not None and d > lock_day and stop < lock_stop:
            stop = lock_stop  # from the session after the lock level was reached (as in the daily backtest)
        if lo <= stop:
            exit_px = op if (after_entry and op < stop) else stop
            status, exit_ts, reason = "STOPPED", ts, ("Locked stop hit" if lock_day is not None and stop == lock_stop
                                                      else "Stop hit")
            lo_min = min(lo_min, exit_px)
            if hi < target:
                hi_max = max(hi_max, hi)
            break
        # On a bar bought intraday at the EMA, the high may have come before the dip: only a close at/above counts.
        if (cl >= target) if (intraday_entry and i == 0) else (hi >= target):
            exit_px = op if (i > 0 and op > target) else target
            status, exit_ts, reason = "TARGET", ts, f"{TARGET_R:g}R target hit"
            hi_max = max(hi_max, exit_px)
            lo_min = min(lo_min, lo)
            break
        part_hit = (cl if (intraday_entry and i == 0) else hi) >= entry + risk
        if half_at_1r and part_px is None and part_hit:
            part_px, part_ts = (max(entry + risk, op) if after_entry else entry + risk), ts
        if lock_at is not None and lock_day is None and ((cl if (intraday_entry and i == 0) else hi) >= lock_at):
            lock_day = d
        hi_max = max(hi_max, hi)
        lo_min = min(lo_min, lo)
        if trend and _is_session_last_bar(ts, cfg):
            # A trade bought intraday is not judged on its own buy day's close (as in the backtest).
            if (ema_tf == "1d" or _is_week_last_session(d)) and not (intraday_entry and d == df.index[0].date()):
                ema = _ema_at(trend_bars, d, cl, ema_tf, span)
                if ema is not None:
                    trade[ema_key] = round(ema, 2)
                    closes_below = closes_below + 1 if cl < ema else 0
                    if cl < ema and not (ema_after_half and part_px is None) and (closes_below >= 2 or not two_closes):
                        status, exit_px, exit_ts, reason = ("EMA_EXIT", cl, ts, (
                            f"Two {tf_word} closes below the {span} EMA" if two_closes
                            else f"{period_word} closed below {tf_word} {span} EMA"))
                        break
            if len(sessions) >= max_sessions:
                status, exit_px, exit_ts, reason = "EXPIRED", cl, ts, f"Time exit after {max_sessions} sessions"
                break
        elif _is_session_last_bar(ts, cfg):
            if rule == "breakout" and cl < brk:
                status, exit_px, exit_ts, reason = "FAILED", cl, ts, "Closed back below breakout"
                break
            if len(sessions) >= max_sessions:
                status, exit_px, exit_ts, reason = "EXPIRED", cl, ts, f"Time exit after {max_sessions} sessions"
                break

    last_ts = df.index[-1] if exit_ts is None else exit_ts
    last_px = float(df["close"].iloc[-1]) if exit_px is None else float(exit_px)
    trade["status"] = status
    trade["sessions_held"] = len(sessions)
    trade["last_price"] = round(last_px, 2)
    trade["last_time"] = _iso(last_ts)
    if part_px is not None:
        # Half sold at +1R; the R and % returns cover the whole position (half + the rest at the last / exit price).
        trade.update({"partial_price": round(part_px, 2), "partial_time": _iso(part_ts),
                      "partial_r": round((part_px - entry) / risk, 2)})
        trade["r_multiple"] = round(0.5 * (part_px - entry) / risk + 0.5 * (last_px - entry) / risk, 2)
        trade["pct_return"] = round((0.5 * part_px / entry + 0.5 * last_px / entry - 1.0) * 100.0, 2)
    else:
        for k in ("partial_price", "partial_time", "partial_r"):
            trade.pop(k, None)
        trade["r_multiple"] = round((last_px - entry) / risk, 2)
        trade["pct_return"] = round((last_px / entry - 1.0) * 100.0, 2)
    if two_closes:
        trade["closes_below_ema"] = closes_below
        if lock_at is not None:
            trade.update({"lock_at": round(lock_at, 2), "lock_stop": round(lock_stop, 2),
                          "stop_locked": lock_day is not None})
    trade["mfe_r"] = round((hi_max - entry) / risk, 2)
    trade["mae_r"] = round((lo_min - entry) / risk, 2)
    if trend:
        # Warn when the day / week so far is below its 21 EMA: the trade exits if that period closes there.
        live_ema = (_ema_at(trend_bars, pd.Timestamp(last_ts).date(), last_px, ema_tf, span)
                    if status == "OPEN" else None)
        if live_ema is not None:
            trade[ema_key] = round(live_ema, 2)
        trade["below_ema"] = bool(live_ema is not None and last_px < live_ema
                                  and not (ema_after_half and part_px is None)
                                  and not (two_closes and closes_below < 1))  # v1 base: only the 2nd close exits
        trade["below_breakout"] = False
    else:
        trade["below_breakout"] = bool(rule == "breakout" and status == "OPEN" and last_px < brk)
    if exit_ts is not None:
        trade["exit_time"] = _iso(exit_ts)
        trade["exit_price"] = round(float(exit_px), 2)
        trade["exit_reason"] = reason
    return trade


UNIVERSE_LABELS = {"SP500": "S&P 500", "NDX": "Nasdaq-100", "SP500+NDX": "S&P 500 + Nasdaq-100",
                   "NYSE": "Other NYSE ($10+)", "MidSmall": "S&P 400 + 600"}
RVOL_BUCKETS = (("< 1.0x", 0.0, 1.0), ("1.0-1.5x", 1.0, 1.5), ("1.5-2.0x", 1.5, 2.0), ("2.0x+", 2.0, float("inf")))


def rel_volume(t: Dict[str, Any]) -> Optional[float]:
    """Relative volume at trigger: same-time-of-day RVol when available, else volume vs 20-bar average."""
    for key in ("rvol_ratio", "vol_ratio"):
        v = t.get(key)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def _rvol_group(t: Dict[str, Any]) -> str:
    v = rel_volume(t)
    if v is None:
        return "n/a"
    return next(label for label, lo, hi in RVOL_BUCKETS if lo <= v < hi)


MARKET_LABELS = {"HEALTHY": "Healthy", "CAUTION": "Caution", "WEAK": "Weak"}


def _earnings_group(t: Dict[str, Any]) -> str:
    days = t.get("earnings_days")
    if days is not None and 0 <= int(days) <= 7:
        return "Within 7 days"
    return "None within 7 days" if t.get("earnings_checked") else "n/a"


#: Breakdown dimensions: (key, label, group function, fixed group order or None to sort by trade count)
BREAKDOWNS = (
    ("timeframe", "Timeframe", lambda t: str(t.get("trigger_tf", "")).upper(), ["1H", "1D", "1W"]),
    ("readiness", "Readiness", lambda t: f"{t['readiness_score']}/4" if t.get("readiness_score") is not None else "n/a",
     ["0/4", "1/4", "2/4", "3/4", "4/4", "n/a"]),
    ("rvol", "Rel. Volume", _rvol_group, [b[0] for b in RVOL_BUCKETS] + ["n/a"]),
    ("coil", "Coil", lambda t: str(t.get("coil_tag") or "n/a"), ["TIGHT", "WIDE", "n/a"]),
    ("sector", "Sector", lambda t: str(t.get("sector") or "Other"), None),
    ("universe", "Universe", lambda t: UNIVERSE_LABELS.get(str(t.get("universe")), str(t.get("universe") or "US")), None),
    ("market", "Market", lambda t: MARKET_LABELS.get(str(t.get("market_state")), "n/a"), ["Healthy", "Caution", "Weak", "n/a"]),
    ("earnings", "Earnings", _earnings_group, ["Within 7 days", "None within 7 days", "n/a"]),
)


def _bucket(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    closed = [t for t in items if t["status"] in CLOSED and t.get("r_multiple") is not None]
    rs = [float(t["r_multiple"]) for t in closed]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    mfe = [float(t["mfe_r"]) for t in items if t["status"] in CLOSED + ("OPEN",) and t.get("mfe_r") is not None]
    return {
        "total": len(items),
        "pending": sum(1 for t in items if t["status"] == "PENDING"),
        "open": sum(1 for t in items if t["status"] == "OPEN"),
        "warning": sum(1 for t in items if t["status"] == "OPEN" and t.get("below_breakout")),
        "closed": len(closed),
        "skipped": sum(1 for t in items if t["status"] == "SKIPPED"),
        "by_status": {s: sum(1 for t in items if t["status"] == s) for s in CLOSED},
        "win_rate_pct": round(len(wins) / len(rs) * 100.0, 1) if rs else None,
        "avg_r": round(statistics.mean(rs), 2) if rs else None,
        "total_r": round(sum(rs), 2) if rs else None,
        "avg_win_r": round(statistics.mean(wins), 2) if wins else None,
        "avg_loss_r": round(statistics.mean(losses), 2) if losses else None,
        "avg_best_r": round(statistics.mean(mfe), 2) if mfe else None,
        "open_r": round(sum(float(t["r_multiple"]) for t in items
                            if t["status"] == "OPEN" and t.get("r_multiple") is not None), 2),
    }


def compute_breakdowns(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Results grouped by setup attributes recorded at trigger time (skipped trades excluded)."""
    usable = [t for t in trades if t["status"] != "SKIPPED"]
    out: Dict[str, Any] = {}
    for key, label, fn, order in BREAKDOWNS:
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for t in usable:
            groups.setdefault(fn(t), []).append(t)
        if order:
            names = [g for g in order if g in groups] + sorted(g for g in groups if g not in order)
        else:
            names = sorted(groups, key=lambda g: (-len(groups[g]), g))
        out[key] = {"label": label, "groups": [dict(_bucket(groups[g]), group=g) for g in names]}
    return out


def compute_stats(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    out = _bucket(trades)
    out["by_timeframe"] = {tf: _bucket([t for t in trades if t["trigger_tf"] == tf]) for tf in TF_ORDER}
    out["breakdowns"] = compute_breakdowns(trades)
    return out


def ledger_view(ledger: Dict[str, Any], max_closed: int = 200) -> Dict[str, Any]:
    """Payload for summary.json: stats over the whole ledger plus active trades and the latest closed ones."""
    trades = ledger.get("trades", [])
    active = [t for t in trades if t["status"] in ACTIVE]
    done = [t for t in trades if t["status"] not in ACTIVE]
    done.sort(key=lambda t: str(t.get("exit_time") or t.get("trigger_close_et")), reverse=True)
    active.sort(key=lambda t: str(t.get("trigger_close_et")), reverse=True)
    return {"stats": compute_stats(trades), "max_sessions": DEFAULT_MAX_SESSIONS, "target_r": TARGET_R,
            "trend_max_sessions": TREND_MAX_SESSIONS, "weekly_max_sessions": TREND_MAX_SESSIONS,
            "exit_rules": EXIT_RULES,
            "curve": running_total(trades), "items": active + done[:max_closed]}


def running_total(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every closed trade (skipped ones excluded) in exit order with the running total of R, for the chart."""
    closed = [t for t in trades if t["status"] in CLOSED and t.get("r_multiple") is not None and t.get("exit_time")]
    closed.sort(key=lambda t: (str(t["exit_time"]), str(t.get("trigger_close_et")), t["symbol"]))
    total = 0.0
    out: List[Dict[str, Any]] = []
    for t in closed:
        total += float(t["r_multiple"])
        out.append({"symbol": t["symbol"], "tf": t["trigger_tf"], "status": t["status"],
                    "exit_time": t["exit_time"], "r": float(t["r_multiple"]), "total_r": round(total, 2)})
    return out


def backfill_rows_from_signals_log(csv_path: Path, provider: Any, lookback_map: Dict[str, int],
                                   now: dt.datetime, cfg: Dict[str, Any] = CONFIG,
                                   max_age_days: int = 30) -> List[Dict[str, Any]]:
    """Rebuild trade plans for recent signal-log breakouts by re-evaluating each trigger bar as of its close.

    Used once, when the ledger does not exist yet, so the Triggered Trades view starts with recent history.
    """
    import csv

    if not csv_path.exists():
        return []
    with csv_path.open("r", encoding="utf-8", errors="ignore", newline="") as fh:
        raw = list(csv.DictReader(fh))
    cutoff = to_et(now) - dt.timedelta(days=max_age_days)
    rows: List[Dict[str, Any]] = []
    seen = set()
    for r in raw:
        tf = str(r.get("timeframe", "")).strip().lower()
        sym = str(r.get("symbol", "")).strip().upper()
        ts_raw = str(r.get("timestamp", "")).strip()
        conf = str(r.get("confirmed", "")).strip().lower()
        if tf not in TF_ORDER or not sym or not ts_raw or conf != "true" or (sym, tf, ts_raw) in seen:
            continue
        seen.add((sym, tf, ts_raw))
        try:
            ts = pd.Timestamp(ts_raw)
            ts = ts.tz_localize("America/New_York") if ts.tzinfo is None else ts.tz_convert("America/New_York")
            if ts < pd.Timestamp(cutoff):
                continue
            df = provider.fetch_ohlcv(sym, tf, lookback_days=int(lookback_map.get(tf, 365)), refresh_cache=False)
            if df is None or df.empty:
                continue
            if tf in ("1d", "1w"):
                hist = df[df.index.normalize() <= ts.normalize()]
            else:
                hist = df[df.index <= ts]
            if hist.empty or abs((hist.index[-1] - ts).total_seconds()) > (86400 * 6 if tf == "1w" else 3600):
                continue
            as_of = bar_close_dt(hist.index[-1], tf, cfg)
            ev = evaluate_latest_bar(hist, sym, tf, cfg=cfg, closed_only=False, now=as_of)
        except Exception as exc:
            log.debug("Backfill skipped %s %s %s: %s", sym, tf, ts_raw, exc)
            continue
        # Only keep triggers that still re-qualify as breakouts on today's data, so plans are trustworthy.
        if ev is None or not ev.passed_required or not (0 < float(ev.coil_low) < float(ev.close)):
            continue
        rows.append({
            "symbol": sym,
            "timeframe": tf,
            "timestamp": str(hist.index[-1]),
            "close": float(ev.close),
            "breakout_level": float(ev.breakout_level),
            "stop": float(ev.coil_low),
            "risk_pct": float(ev.risk_pct),
            "readiness_score": int(ev.readiness_score),
            "quality_score": int(ev.quality_score),
            "rvol_ratio": ev.rvol_ratio,
            "vol_ratio": float(ev.vol_ratio),
            "coil_tag": "TIGHT" if ev.is_tight_coil else "WIDE",
            "coil_width_pct": float(ev.coil_width_pct),
            "setup": ev.setup_type or "HORIZONTAL",
        })
    return rows


def update_ledger(ledger_path: Path, breakout_rows: List[Dict[str, Any]], provider: Any,
                  lookback_map: Dict[str, int], now: dt.datetime, cfg: Dict[str, Any] = CONFIG,
                  signals_csv: Optional[Path] = None, meta: Optional[Dict[str, Dict[str, Any]]] = None,
                  sector_resolver: Optional[Callable[[List[str]], Dict[str, str]]] = None) -> Dict[str, Any]:
    """Load, register new breakouts, advance all active trades, save, and return the summary view."""
    first_run = not ledger_path.exists()
    ledger = load_ledger(ledger_path)
    if first_run and signals_csv is not None:
        try:
            back_rows = backfill_rows_from_signals_log(signals_csv, provider, lookback_map, now, cfg)
            for br in back_rows:
                br.update({k: v for k, v in (meta or {}).get(br["symbol"], {}).items() if v is not None})
            n = len(register_triggers(ledger, back_rows, now, cfg, backfilled=True))
            log.info("Trade ledger: backfilled %d trades from %s", n, signals_csv.name)
        except Exception as exc:
            log.warning("Trade ledger backfill failed: %s", exc)
    created = register_triggers(ledger, breakout_rows, now, cfg)
    if created:
        log.info("Trade ledger: %d new trades (%s)", len(created), ", ".join(created[:10]))
    missing_sector = sorted({t["symbol"] for t in ledger["trades"]
                             if (not t.get("sector") or t["sector"] == "Other")
                             and t.get("sector_checked") != SECTOR_CHECK_VERSION})
    if missing_sector and sector_resolver is not None:
        try:
            found = sector_resolver(missing_sector)
            for t in ledger["trades"]:
                if t["symbol"] in missing_sector:
                    t["sector"] = found.get(t["symbol"]) or t.get("sector") or "Other"
                    t["sector_checked"] = SECTOR_CHECK_VERSION
        except Exception as exc:
            log.warning("Trade ledger: sector lookup failed: %s", exc)
    for trade in ledger["trades"]:
        if trade["status"] in TERMINAL:
            continue
        try:
            bars = provider.fetch_ohlcv(trade["symbol"], "1h", lookback_days=int(lookback_map.get("1h", 180)),
                                        refresh_cache=False)
        except Exception as exc:
            log.debug("Trade ledger: no 1h bars for %s: %s", trade["symbol"], exc)
            continue
        trend_bars = None
        rule = EXIT_RULES.get(str(trade.get("trigger_tf", "")).lower())
        if rule in TREND_RULES:
            ema_tf = TREND_RULES[rule][0]
            try:
                trend_bars = provider.fetch_ohlcv(trade["symbol"], ema_tf,
                                                  lookback_days=int(lookback_map.get(ema_tf, 500)), refresh_cache=False)
            except Exception as exc:
                log.debug("Trade ledger: no %s bars for %s: %s", ema_tf, trade["symbol"], exc)
        update_trade(trade, bars, now, cfg, trend_bars=trend_bars)
    save_ledger(ledger_path, ledger)
    return ledger_view(ledger)
