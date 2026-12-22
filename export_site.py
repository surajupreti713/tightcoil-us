#!/usr/bin/env python3
"""
Static Site Exporter for the US Tight-Coil Momentum Breakout Screener
=====================================================================

Runs the live S&P 500 + Nasdaq-100 scan across 1w / 1d / 1h / 15m and
exports static JSON files to ``docs/data/`` so the GitHub Pages frontend
can display interactive results and TradingView Lightweight Charts without
needing a Python backend server.

Usage:
    python export_site.py
    python export_site.py --output-dir docs/data --closed-only
    python export_site.py --symbols NVDA,AAPL --output-dir tmp_site
    python export_site.py --include-midsmall          # add S&P 400 + 600
    python export_site.py --include-nyse --min-price 10   # add all NYSE common stocks priced >= $10
    python export_site.py --include-nyse --include-nasdaq --min-price 10   # ... and all Nasdaq-listed stocks
    python export_site.py --provider alpaca           # needs ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY
"""

from __future__ import annotations

import argparse
import copy
import csv
import datetime as dt
import html
import json
import logging
import math
import os
import re
import statistics
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import pandas as pd

from providers import (
    ET,
    AlpacaProvider,
    YFinanceProvider,
    fetch_midsmall_symbols,
    fetch_nasdaq100_symbols,
    fetch_nasdaq_symbols,
    fetch_nyse_symbols,
    fetch_sp500_symbols,
    format_yf_ticker,
    is_trading_day,
    normalize_us_symbol,
    now_et,
    read_symbol_lines,
    session_bounds,
)
from screener import (
    CONFIG,
    DEFAULT_SYMBOLS,
    RuleEval,
    append_signals_log,
    bar_close_dt,
    check_liquidity,
    compute_indicators,
    drop_open_bar,
    is_market_open,
    run_scan_once,
    send_telegram_alert,
)
from trade_ledger import update_ledger
import options_check
import momentum_watchlist
import pullback_scan

log = logging.getLogger("export_site")

#: Optional public URL of your GitHub Pages site, appended to Telegram alerts (e.g. https://you.github.io/repo/).
SITE_URL = os.environ.get("SITE_URL", "").strip()

DEFAULT_TIMEFRAMES: Tuple[str, ...] = ("1w", "1d", "1h")
BUNDLED_SECTORS_FILE = Path(__file__).resolve().parent / "universe" / "sectors.json"
DEFAULT_CHART_BARS = 120
DEFAULT_NEAR_MISS_LIMIT = 20
DEFAULT_SIGNALS_TAIL = 60


def _read_symbol_file(path: Path) -> List[str]:
    if not path.exists():
        return []
    return read_symbol_lines(path.read_text(encoding="utf-8", errors="ignore"))


def resolve_export_universe(
    base_dir: Path,
    include_midsmall: bool = False,
    explicit_symbols: Optional[Sequence[str]] = None,
    include_nyse: bool = False,
    include_nasdaq: bool = False,
) -> Tuple[List[str], Dict[str, str], Dict[str, int]]:
    """
    Build the deduplicated scan universe: S&P 500 + Nasdaq-100 (optionally + S&P 400/600 and all NYSE
    common stocks).

    Each index list is refreshed live (Wikipedia) and falls back to the cached ``*_symbols.txt``
    file, then to the bundled ``universe/`` snapshot, then to ``DEFAULT_SYMBOLS``.
    Universe tags: ``SP500``, ``NDX``, ``SP500+NDX``, ``MidSmall``, ``NYSE`` (NYSE-listed, not in the
    S&P 500 / Nasdaq-100), ``NASDAQ`` (Nasdaq-listed, not in the S&P 500 / Nasdaq-100), or ``Custom``.
    """
    if explicit_symbols:
        cleaned: List[str] = []
        tags: Dict[str, str] = {}
        for s in explicit_symbols:
            sym = normalize_us_symbol(str(s))
            if sym and sym not in tags:
                cleaned.append(sym)
                tags[sym] = "Custom"
        return cleaned, tags, {"Custom": len(cleaned)}

    def _load(fetcher: Any, fname: str, label: str) -> List[str]:
        try:
            return fetcher(output_path=base_dir / fname, timeout=25)
        except Exception as exc:
            log.warning("%s list unavailable (%s); trying cached %s", label, exc, fname)
            return _read_symbol_file(base_dir / fname)

    sp_syms = _load(fetch_sp500_symbols, "sp500_symbols.txt", "S&P 500")
    if not sp_syms:
        log.warning("Using DEFAULT_SYMBOLS fallback for S&P 500 list (%d symbols).", len(DEFAULT_SYMBOLS))
        sp_syms = list(DEFAULT_SYMBOLS)
    ndx_syms = _load(fetch_nasdaq100_symbols, "nasdaq100_symbols.txt", "Nasdaq-100")
    mid_syms: List[str] = _load(fetch_midsmall_symbols, "midsmall_symbols.txt", "S&P 400/600") if include_midsmall else []
    nyse_syms: List[str] = _load(fetch_nyse_symbols, "nyse_symbols.txt", "NYSE") if include_nyse else []
    nasdaq_syms: List[str] = (_load(fetch_nasdaq_symbols, "nasdaq_symbols.txt", "Nasdaq-listed")
                              if include_nasdaq else [])

    sp_set = set(sp_syms)
    ndx_set = set(ndx_syms)
    nyse_set = {normalize_us_symbol(x) for x in nyse_syms}
    nasdaq_set = {normalize_us_symbol(x) for x in nasdaq_syms}

    combined: List[str] = []
    seen: Set[str] = set()
    for src in (sp_syms, ndx_syms, mid_syms, nyse_syms, nasdaq_syms):
        for sym in src:
            s = normalize_us_symbol(sym)
            if s and s not in seen:
                seen.add(s)
                combined.append(s)

    tags = {}
    for sym in combined:
        in_sp = sym in sp_set
        in_ndx = sym in ndx_set
        if in_sp and in_ndx:
            tags[sym] = "SP500+NDX"
        elif in_sp:
            tags[sym] = "SP500"
        elif in_ndx:
            tags[sym] = "NDX"
        elif sym in nyse_set:
            tags[sym] = "NYSE"
        elif sym in nasdaq_set:
            tags[sym] = "NASDAQ"
        else:
            tags[sym] = "MidSmall"

    counts = {
        "SP500": len(sp_set),
        "NDX": len(ndx_set),
        "MidSmall": len(mid_syms),
        "NYSE": len(nyse_set),
        "NYSEOther": sum(1 for t in tags.values() if t == "NYSE"),
        "NASDAQ": len(nasdaq_set),
        "NASDAQOther": sum(1 for t in tags.values() if t == "NASDAQ"),
        "TotalUnique": len(combined),
    }
    return combined, tags, counts


def compute_confluence_map(
    results_by_tf: Dict[str, List[RuleEval]],
    current_tf: Optional[str] = None,
) -> Dict[str, str]:
    """Map SYMBOL -> active setup timeframes across 1w/1d/1h/15m (breakouts + watchlist)."""
    hits: Dict[str, List[str]] = {}
    for tf in ("1w", "1d", "1h", "15m"):
        for ev in results_by_tf.get(tf, []):
            if ev.passed_required or ev.is_coiling_watchlist:
                hits.setdefault(ev.symbol, []).append(tf)
    out: Dict[str, str] = {}
    for sym, tfs in hits.items():
        others = [t for t in tfs if t != current_tf]
        out[sym] = "+".join(others) if current_tf else "+".join(tfs)
    return out


def compute_pivot_levels(
    df: pd.DataFrame,
    timeframe: str,
    pivot_mode: str = "Auto",
) -> Optional[Dict[str, Any]]:
    """Compute Standard Floor Pivot Points (P, R1, R2, S1, S2) from the previous period."""
    if df is None or df.empty or pivot_mode == "Off":
        return None

    mode = "Daily" if timeframe in ("15m", "1h") else "Monthly"
    if pivot_mode != "Auto":
        mode = pivot_mode

    idx = df.index
    if mode == "Daily":
        keys = pd.Series(idx.date, index=idx)
    elif mode == "Weekly":
        iso = idx.isocalendar()
        keys = pd.Series(list(zip(iso.year, iso.week)), index=idx)
    elif mode == "Monthly":
        keys = pd.Series(list(zip(idx.year, idx.month)), index=idx)
    else:
        return None

    unique_keys = list(dict.fromkeys(keys.tolist()))
    if len(unique_keys) < 2:
        return None

    prev_slice = df[keys == unique_keys[-2]]
    cur_count = int((keys == unique_keys[-1]).sum())
    if prev_slice.empty:
        return None

    h = float(prev_slice["high"].max())
    l = float(prev_slice["low"].min())
    c = float(prev_slice["close"].iloc[-1])
    p = (h + l + c) / 3.0
    return {
        "mode": mode,
        "cur_bars": max(cur_count, 1),
        "P": round(p, 2),
        "R1": round(2.0 * p - l, 2),
        "R2": round(p + (h - l), 2),
        "S1": round(2.0 * p - h, 2),
        "S2": round(p - (h - l), 2),
    }


def _safe_float(val: Any, ndigits: int = 2) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, ndigits)


def _chart_time(ts: pd.Timestamp, timeframe: str) -> Any:
    """Format timestamp for TradingView Lightweight Charts as US/Eastern wall-clock time."""
    if ts.tzinfo is not None:
        local = ts.tz_convert(ET).tz_localize(None)
    else:
        local = ts
    if timeframe in ("1d", "1w"):
        return local.strftime("%Y-%m-%d")
    return int(local.to_pydatetime().replace(tzinfo=dt.timezone.utc).timestamp())


def build_rules_metadata(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Build exact rule & glossary documentation directly from scanner ``CONFIG``."""
    tfs = cfg["timeframes"]
    tf15, tf1h, tf1d = tfs["15m"], tfs["1h"], tfs["1d"]
    tf1w = tfs.get("1w", tf1d)
    bonus = cfg["bonus"]
    wedge = cfg["wedge"]
    contr_max = float(cfg["contraction_ratio_max"])
    base_bars = int(cfg["contraction_baseline_bars"])
    strong_min = float(cfg["strong_close_min"])
    fresh_n = int(cfg.get("fresh_breakout_lookback", 5))
    vol_mult = float(cfg["volume_mult_min"])
    vol_bars = int(cfg["volume_avg_bars"])
    coil_min = int(cfg.get("coil_min_bars", 3))
    watch_dist = float(cfg.get("watchlist_max_dist_pct", 2.0))
    hug_pct = float(bonus["ema_hug_pct"])
    hug_frac = int(round(float(bonus["ema_hug_min_fraction"]) * 100))

    rules_list = [
        {
            "id": "trend",
            "label": "Trend alignment",
            "threshold": "1W/1D: Close > EMA50 > EMA200 | 1H/15M: EMA9 > EMA21 > EMA50 > EMA200",
            "explanation": "Confirms an established uptrend before looking for breakouts.",
            "required_on": ["1w", "1d", "1h", "15m"],
            "counts_toward_ready": False,
        },
        {
            "id": "emas_rising",
            "label": "Rising EMAs",
            "threshold": f"EMA21 & EMA50 higher vs {tf1w['ema_rising_lookback']}b (1W) / {tf1d['ema_rising_lookback']}b (1D) / {tf1h['ema_rising_lookback']}b (1H) / {tf15['ema_rising_lookback']}b (15M)",
            "explanation": "Medium- and fast-trend averages must be sloping upward.",
            "required_on": ["1w", "1d", "1h", "15m"],
            "counts_toward_ready": False,
        },
        {
            "id": "breakout",
            "label": "Price breakout",
            "threshold": (
                f"Close > prior {tf1w['breakout_lookback']}b high (1W) / {tf1d['breakout_lookback']}b (1D) / "
                f"{tf1h['breakout_lookback']}b (1H) / {tf15['breakout_lookback']}b (15M), or descending wedge ({wedge['min_age']}-{wedge['max_age']}b)"
            ),
            "explanation": "Triggers when price closes decisively above horizontal resistance or a converging wedge upper trendline.",
            "required_on": ["1w", "1d", "1h", "15m"],
            "counts_toward_ready": False,
        },
        {
            "id": "fresh_breakout",
            "label": "Fresh breakout",
            "threshold": f"No prior breakout in last {fresh_n} bars",
            "explanation": "Filters out late, already-extended continuation bars.",
            "required_on": ["1w", "1d", "1h", "15m"],
            "counts_toward_ready": False,
        },
        {
            "id": "not_extended",
            "label": "Not extended above EMA21",
            "threshold": f"1W <= {tf1w['max_ext_ema21_pct']:.1f}% | 1D <= {tf1d['max_ext_ema21_pct']:.1f}% | 1H <= {tf1h['max_ext_ema21_pct']:.1f}% | 15M <= {tf15['max_ext_ema21_pct']:.1f}%",
            "explanation": "Prevents chasing stocks stretched far above their 21-period EMA.",
            "required_on": ["1w", "1d", "1h", "15m"],
            "counts_toward_ready": False,
        },
        {
            "id": "strong_close",
            "label": "Strong candle close",
            "threshold": f"(Close - Low) / (High - Low) >= {strong_min:.2f}",
            "explanation": "Breakout bar must close in the top 30% of its intraday/bar range.",
            "required_on": ["1w", "1d", "1h", "15m"],
            "counts_toward_ready": False,
        },
        {
            "id": "coil_range",
            "label": "Tight coil range",
            "threshold": (
                f"{coil_min}-{tf1w['coil_bars']}b <= {tf1w['coil_max_range_pct']:.1f}% (1W, bonus) | "
                f"{coil_min}-{tf1d['coil_bars']}b <= {tf1d['coil_max_range_pct']:.1f}% (1D, bonus) | "
                f"{coil_min}-{tf1h['coil_bars']}b <= {tf1h['coil_max_range_pct']:.1f}% (1H) | "
                f"{coil_min}-{tf15['coil_bars']}b <= {tf15['coil_max_range_pct']:.1f}% (15M)"
            ),
            "explanation": "Price pauses inside a narrow consolidation box before expanding.",
            "required_on": ["1h", "15m"],
            "counts_toward_ready": True,
            "ready_criterion": f"Counts toward Ready when CoilW% <= 80% of timeframe max",
        },
        {
            "id": "coil_contraction",
            "label": "Volatility contraction",
            "threshold": f"Avg coil bar range < {contr_max:.2f}x prior {base_bars}b baseline",
            "explanation": "Bars inside the coil must compress compared with prior volatility (required on 1H/15M, bonus on 1D).",
            "required_on": ["1h", "15m"],
            "counts_toward_ready": True,
            "ready_criterion": "Counts toward Ready when contraction ratio <= 0.85",
        },
        {
            "id": "volume",
            "label": "Breakout volume surge (Optional)",
            "threshold": f"RVol (forming) or VolX (closed) > {vol_mult:.1f}x {vol_bars}b avg",
            "explanation": "Optional volume confirmation on the breakout candle (WARN if low unless --volume mode is enabled). Does not count toward Ready n/4.",
            "required_on": [],
            "counts_toward_ready": False,
        },
    ]

    terms = {
        "TIGHT": "Both Tight Coil Range and Volatility Contraction pass on that timeframe.",
        "WIDE": "One or both coil rules did not pass (lower-quality expansion on 1D where coils are optional).",
        "DryVol": f"Average volume inside the coil is below the preceding {base_bars}-bar baseline volume (quiet supply absorption). Counts 1 point toward Ready.",
        "RVol": f"Time-of-day Relative Volume comparing cumulative 15m volume against the same time across the last {vol_bars} sessions.",
        "Ready": (
            f"Pre-breakout tightness score (0-4): "
            f"(1) Contraction <= 0.85, "
            f"(2) CoilW% <= 80% of max, "
            f"(3) DryVol (coil avg vol < {base_bars}b baseline), "
            f"(4) >= {hug_frac}% of coil closes within {hug_pct:.1f}% of EMA9. "
            f"Note: Breakout-bar volume is excluded."
        ),
        "Dist%": f"Percent below breakout trigger: (Trigger - Close) / Close * 100 (Watchlist max {watch_dist:.1f}%).",
        "CoilW%": "Consolidation box height as percent of close: (Coil High - Coil Low) / Close * 100.",
        "Conf": "Multi-timeframe confluence: other timeframes (1D / 1H / 15M) where the symbol is also breaking out or coiling.",
        "Risk%": "Stop distance from entry/trigger to coil low: (Entry - Stop) / Entry * 100.",
        "RSI(14)": "14-period Wilder Relative Strength Index showing momentum strength (typically 55-75 on healthy coils).",
        "RS SPY": "20-bar percentage outperformance of the stock relative to the S&P 500 ETF (SPY) over the same bars.",
        "2R / 3R": "Reward-to-risk target projections from Entry/Trigger using Risk = (Entry - Stop).",
        "Sector": "GICS-style sector (via Yahoo Finance) for spotting sector-wide momentum clusters.",
        "52W High%": "Percent distance of close from the 52-week (252-session) daily high (0.00% = at high).",
        "Earnings": "Upcoming earnings announcement within 7 days (gap-risk warning).",
    }
    return {"rules": rules_list, "terms": terms}


def _breakout_status(ev: RuleEval, now_dt: dt.datetime, cfg: Dict[str, Any]) -> Tuple[str, str]:
    """Compute machine + human breakout status ('forming', 'triggered_today', 'triggered_Xh_ago')."""
    if ev.is_forming:
        return "forming", "Forming"
    close_dt = bar_close_dt(ev.timestamp, ev.timeframe, cfg)
    now_et_dt = now_dt.astimezone(ET) if now_dt.tzinfo else now_dt.replace(tzinfo=ET)
    elapsed_h = max(0, int((now_et_dt - close_dt).total_seconds() // 3600))
    if ev.timeframe in ("1d", "1w") and close_dt.date() == now_et_dt.date():
        return "triggered_today", "Triggered today"
    if elapsed_h < 1 and close_dt.date() == now_et_dt.date():
        return "triggered_today", "Triggered today"
    hrs = max(1, elapsed_h)
    return f"triggered_{hrs}h_ago", f"Triggered {hrs}h ago"


def eval_to_dict(
    ev: RuleEval,
    universe_tag: str,
    confluence_map: Dict[str, str],
    now_dt: Optional[dt.datetime] = None,
    cfg: Dict[str, Any] = CONFIG,
    rs_map: Optional[Dict[str, float]] = None,
    sector_map: Optional[Dict[str, str]] = None,
    high_52w_map: Optional[Dict[str, float]] = None,
    earnings_map: Optional[Dict[str, Dict[str, Any]]] = None,
    early_entry_map: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """Serialize a RuleEval instance cleanly into JSON-friendly fields."""
    cur_dt = now_dt or now_et()
    if ev.passed_required:
        status, status_label = _breakout_status(ev, cur_dt, cfg)
    else:
        status = "forming" if ev.is_forming else "confirmed"
        status_label = "Forming" if ev.is_forming else "Confirmed"
    entry_ref = float(ev.close if ev.passed_required else ev.breakout_level)
    stop_val = float(ev.coil_low)
    risk_ps = entry_ref - stop_val if (entry_ref > stop_val > 0) else 0.0
    t2r = round(entry_ref + 2.0 * risk_ps, 2) if risk_ps > 0 else None
    t3r = round(entry_ref + 3.0 * risk_ps, 2) if risk_ps > 0 else None
    h52 = (high_52w_map or {}).get(ev.symbol)
    pct_52w = round((float(ev.close) / h52 - 1.0) * 100.0, 2) if (h52 is not None and h52 > 0) else None
    earn = (earnings_map or {}).get(ev.symbol) or {}
    return {
        "symbol": ev.symbol,
        "universe": universe_tag,
        "sector": (sector_map or {}).get(ev.symbol, "Other"),
        "timeframe": ev.timeframe,
        "timestamp": str(ev.timestamp),
        "status": status,
        "status_label": status_label,
        "is_forming": bool(ev.is_forming),
        "confirmed": ev.confirmed,
        "setup": ev.setup_type or "HORIZONTAL",
        "close": round(float(ev.close), 2),
        "pct_change": round(float(ev.pct_change), 2),
        "ext_ema21_pct": round(float(ev.ext_ema21_pct), 2),
        "breakout_level": round(float(ev.breakout_level), 2),
        "stop": round(stop_val, 2),
        "target_2r": t2r,
        "target_3r": t3r,
        "high_52w": _safe_float(h52, 2),
        "pct_from_52w_high": pct_52w,
        "earnings_date": earn.get("date"),
        "earnings_days": earn.get("days"),
        "earnings_time": earn.get("time"),
        "earnings_est": bool(earn.get("est")),
        "early_entry_tfs": list((early_entry_map or {}).get(ev.symbol, [])) if ev.timeframe == "1d" else [],
        "risk_pct": round(float(ev.risk_pct), 2),
        "dist_to_breakout_pct": round(float(ev.dist_to_breakout_pct), 2),
        "coil_width_pct": round(float(ev.coil_width_pct), 2),
        "coil_bars": int(ev.coil_bars),
        "contraction_ratio": round(float(ev.contraction_ratio), 2),
        "strong_close_ratio": round(float(ev.strong_close_ratio), 2),
        "vol_ratio": round(float(ev.vol_ratio), 2),
        "rvol_ratio": _safe_float(ev.rvol_ratio, 2),
        "rsi14": _safe_float(ev.rsi14, 1),
        "rs_spy_pct": _safe_float((rs_map or {}).get(ev.symbol), 2),
        "coil_dry_vol": bool(ev.coil_dry_vol),
        "coil_vol_ratio": round(float(ev.coil_vol_ratio), 2),
        "is_tight_coil": bool(ev.is_tight_coil),
        "coil_tag": "TIGHT" if ev.is_tight_coil else "WIDE",
        "is_fresh": bool(ev.is_fresh),
        "readiness_score": int(ev.readiness_score),
        "quality_score": int(ev.quality_score),
        "is_new": bool(ev.is_new),
        "confluence": confluence_map.get(ev.symbol, "") or "-",
        "passed_required": bool(ev.passed_required),
        "is_coiling_watchlist": bool(ev.is_coiling_watchlist),
        "failed_rules": list(ev.failed_rules),
        "rule_details": dict(ev.rule_details),
        "bonuses": {k: bool(v) for k, v in ev.bonuses.items()},
    }


def _safe_filename(symbol: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", symbol)


def build_symbol_chart_json(
    symbol: str,
    universe_tag: str,
    bars_by_tf: Dict[str, pd.DataFrame],
    evals_by_tf: Dict[str, RuleEval],
    confluence_by_tf: Dict[str, Dict[str, str]],
    cfg: Dict[str, Any],
    generated_at: str,
    bars_to_show: int = DEFAULT_CHART_BARS,
    rs_by_tf: Optional[Dict[str, Dict[str, float]]] = None,
    sector_map: Optional[Dict[str, str]] = None,
    high_52w_map: Optional[Dict[str, float]] = None,
    earnings_map: Optional[Dict[str, Dict[str, Any]]] = None,
    early_entry_map: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """Build lightweight chart JSON payload across available timeframes for one symbol."""
    tf_payloads: Dict[str, Any] = {}
    for tf, df in bars_by_tf.items():
        if df is None or df.empty:
            continue
        df_ind = compute_indicators(df, cfg)
        view = df_ind.tail(bars_to_show).copy()
        if view.empty:
            continue

        candles: List[Dict[str, Any]] = []
        ema9: List[Dict[str, Any]] = []
        ema21: List[Dict[str, Any]] = []
        ema50: List[Dict[str, Any]] = []
        ema200: List[Dict[str, Any]] = []
        rsi14: List[Dict[str, Any]] = []

        for ts, row in view.iterrows():
            t_val = _chart_time(ts, tf)
            o_v = _safe_float(row["open"], 2)
            h_v = _safe_float(row["high"], 2)
            l_v = _safe_float(row["low"], 2)
            c_v = _safe_float(row["close"], 2)
            vol_v = int(row["volume"]) if pd.notna(row["volume"]) else 0
            if None in (o_v, h_v, l_v, c_v):
                continue
            candles.append(
                {
                    "time": t_val,
                    "open": o_v,
                    "high": h_v,
                    "low": l_v,
                    "close": c_v,
                    "volume": vol_v,
                }
            )
            for col, target in (("ema9", ema9), ("ema21", ema21), ("ema50", ema50), ("ema200", ema200), ("rsi14", rsi14)):
                if col in view.columns:
                    v = _safe_float(row[col], 2)
                    if v is not None:
                        target.append({"time": t_val, "value": v})

        ev = evals_by_tf.get(tf)
        eval_dict = (
            eval_to_dict(
                ev,
                universe_tag,
                confluence_by_tf.get(tf, {}),
                rs_map=(rs_by_tf or {}).get(tf),
                sector_map=sector_map,
                high_52w_map=high_52w_map,
                earnings_map=earnings_map,
                early_entry_map=early_entry_map,
            )
            if ev
            else None
        )

        coil_box = None
        wedge_overlay = None
        if ev is not None and len(view) >= 2:
            coil_n = max(int(ev.coil_bars or 0), 3)
            end_pos = len(view) - 2 if ev.passed_required and len(view) > coil_n else len(view) - 1
            start_pos = max(0, end_pos - coil_n + 1)
            if end_pos >= start_pos:
                coil_slice = view.iloc[start_pos : end_pos + 1]
                coil_box = {
                    "start_time": _chart_time(coil_slice.index[0], tf),
                    "end_time": _chart_time(coil_slice.index[-1], tf),
                    "high": round(float(coil_slice["high"].max()), 2),
                    "low": round(float(coil_slice["low"].min()), 2),
                }
            if ev.wedge_coords and len(view) >= 3:
                wc = ev.wedge_coords
                n_bars = len(view)
                try:
                    x0_i = max(0, min(n_bars - 1, n_bars - 1 - int(wc["start_offset"])))
                    x1_i = max(0, min(n_bars - 1, n_bars - 1 - int(wc["end_offset"])))
                    t0 = _chart_time(view.index[x0_i], tf)
                    t1 = _chart_time(view.index[x1_i], tf)
                    wedge_overlay = {
                        "upper": [
                            {"time": t0, "value": round(float(wc["upper_start"]), 2)},
                            {"time": t1, "value": round(float(wc["upper_end"]), 2)},
                        ],
                        "lower": [
                            {"time": t0, "value": round(float(wc["lower_start"]), 2)},
                            {"time": t1, "value": round(float(wc["lower_end"]), 2)},
                        ],
                    }
                except Exception:
                    wedge_overlay = None

        tf_payloads[tf] = {
            "candles": candles,
            "ema9": ema9,
            "ema21": ema21,
            "ema50": ema50,
            "ema200": ema200,
            "rsi14": rsi14,
            "eval": eval_dict,
            "coil_box": coil_box,
            "wedge": wedge_overlay,
            "pivots": compute_pivot_levels(df, tf, "Auto"),
        }

    return {
        "symbol": symbol,
        "universe": universe_tag,
        "sector": (sector_map or {}).get(symbol, "Other"),
        "generated_at_et": generated_at,
        "timeframes": tf_payloads,
    }


_SECTOR_ALIASES: Dict[str, str] = {
    "Financial Services": "Financials",
    "Consumer Cyclical": "Consumer Discretionary",
    "Consumer Defensive": "Consumer Staples",
    "Technology": "Technology",
    "Communication Services": "Communication",
    "Basic Materials": "Materials",
    "Healthcare": "Health Care",
    "Industrials": "Industrials",
    "Energy": "Energy",
    "Utilities": "Utilities",
    "Real Estate": "Real Estate",
}


def _normalize_sector_name(raw: Optional[str]) -> str:
    s = str(raw or "").strip()
    if not s:
        return "Other"
    return _SECTOR_ALIASES.get(s, s)


def _resolve_sectors(
    symbols: Sequence[str],
    cache_dir: Optional[Path],
    provider: Any,
    max_lookups: int = 180,
) -> Dict[str, str]:
    """Resolve sectors from the bundled ``universe/sectors.json``, then ``cache/sectors.json``, then yfinance.

    Yahoo rejects company-info lookups from GitHub Actions runners, so the bundled map (built locally with
    ``scripts/build_sectors.py``) is the main source on CI. Failed lookups are not cached, so they are retried.
    """
    sector_map: Dict[str, str] = {}
    for src in (BUNDLED_SECTORS_FILE, (cache_dir / "sectors.json") if cache_dir is not None else None):
        if src is None or not src.exists():
            continue
        try:
            loaded = json.loads(src.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    key = str(k).upper()
                    if v and (v != "Other" or key not in sector_map):
                        sector_map[key] = str(v)
        except Exception:
            continue
    cache_file = (cache_dir / "sectors.json") if cache_dir is not None else None

    missing = [s for s in symbols if s not in sector_map]
    if missing and isinstance(provider, (YFinanceProvider, AlpacaProvider)):
        try:
            import yfinance as yf
        except Exception:
            yf = None  # type: ignore[assignment]
        if yf is not None:
            dirty = False
            for sym in missing[:max_lookups]:
                try:
                    info = yf.Ticker(format_yf_ticker(sym)).info or {}
                    sec = _normalize_sector_name(info.get("sector"))
                    sector_map[sym] = sec
                    dirty = True
                except Exception:
                    continue
            if dirty and cache_file is not None:
                try:
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    cache_file.write_text(json.dumps(sector_map, indent=2, sort_keys=True), encoding="utf-8")
                except Exception:
                    pass

    return {s: sector_map.get(s, "Other") for s in symbols}


def _resolve_high52w_map(
    provider: Any,
    symbols: Sequence[str],
    lookback_days: int = 365,
) -> Dict[str, float]:
    """Compute 52-week (252-bar) daily high per symbol from cached 1d OHLCV bars."""
    out: Dict[str, float] = {}
    for sym in symbols:
        try:
            df_d = provider.fetch_ohlcv(sym, "1d", lookback_days=int(lookback_days), refresh_cache=False)
            if df_d is not None and not df_d.empty:
                h_max = float(df_d["high"].tail(252).max())
                if h_max > 0:
                    out[sym] = round(h_max, 2)
        except Exception:
            continue
    return out


NASDAQ_EARNINGS_URL = "https://api.nasdaq.com/api/calendar/earnings?date={date}"
EARNINGS_TIME_LABELS = {"time-pre-market": "BMO", "time-after-hours": "AMC"}


def _fetch_nasdaq_earnings_calendar(
    now_date: dt.date,
    cache_dir: Optional[Path] = None,
    days_ahead: int = 45,
    fetch_json: Optional[Any] = None,
) -> Optional[Dict[str, Dict[str, Any]]]:
    """Upcoming earnings for every US company from Nasdaq's public calendar, one request per weekday.

    Returns ``{SYMBOL: {"date": "YYYY-MM-DD", "time": "BMO"|"AMC"|None}}`` (earliest date per symbol), or ``None``
    when the calendar could not be read at all, so callers can fall back to per-symbol lookups. Cached per day in
    ``cache/earnings_calendar.json``.
    """
    cache_file = (cache_dir / "earnings_calendar.json") if cache_dir is not None else None
    today_str = now_date.isoformat()
    if cache_file is not None and cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if (cached.get("fetched") == today_str and isinstance(cached.get("calendar"), dict)
                    and int(cached.get("days_ahead", 9)) >= days_ahead):
                return cached["calendar"]
        except Exception:
            pass

    if fetch_json is None:
        def fetch_json(url: str) -> Any:
            import requests

            resp = requests.get(url, timeout=8, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
            })
            resp.raise_for_status()
            return resp.json()

    calendar: Dict[str, Dict[str, Any]] = {}
    ok_days, fails, read_to = 0, 0, now_date
    started = time.monotonic()
    for offset in range(days_ahead + 1):
        day = now_date + dt.timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        # Days past the first two weeks are best effort: stop on a time budget or repeated failures.
        if offset > 13 and (time.monotonic() - started > 90 or fails >= 2):
            log.info("Earnings calendar: stopped early at %s (time budget or failures).", day)
            break
        try:
            payload = fetch_json(NASDAQ_EARNINGS_URL.format(date=day.isoformat()))
            rows = ((payload or {}).get("data") or {}).get("rows") or []
        except Exception as exc:
            log.debug("Nasdaq earnings calendar failed for %s: %s", day, exc)
            fails += 1
            continue
        ok_days += 1
        read_to = day
        for row in rows:
            sym = str(row.get("symbol") or "").strip().upper().replace("/", ".").replace("-", ".")
            if not sym or sym in calendar:
                continue
            calendar[sym] = {"date": day.isoformat(), "time": EARNINGS_TIME_LABELS.get(str(row.get("time") or ""))}
    if not ok_days:
        log.warning("Nasdaq earnings calendar unavailable; falling back to per-symbol lookups.")
        return None
    log.info("Earnings calendar: %d companies reporting in the next %d days (%d days read).",
             len(calendar), days_ahead + 1, ok_days)
    if cache_file is not None:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps({"fetched": today_str, "days_ahead": (read_to - now_date).days,
                                              "calendar": calendar},
                                             sort_keys=True), encoding="utf-8")
        except Exception:
            pass
    return calendar


YAHOO_QUOTE_URL = "https://query1.finance.yahoo.com/v7/finance/quote"


def fetch_yahoo_quotes(tickers: List[str]) -> List[Dict[str, Any]]:
    from yfinance.data import YfData

    resp = YfData().get(YAHOO_QUOTE_URL, params={"symbols": ",".join(tickers)})
    return resp.json()["quoteResponse"]["result"]


def _fetch_yahoo_earnings_calendar(
    symbols: Iterable[str],
    now_date: dt.date,
    fetch_quotes: Optional[Any] = None,
    batch: int = 150,
) -> Optional[Dict[str, Dict[str, Any]]]:
    """Next earnings date per symbol from Yahoo's quote service (150 stocks per request).

    Returns ``{SYMBOL: {"date", "time", "est"?}}``, or ``None`` when most requests failed. ``est`` marks dates the
    company has not confirmed; those get no BMO/AMC time. A symbol that is missing has no known date (Yahoo gave
    none, or only an old one), which is not the same as "no earnings soon".
    """
    fetch_quotes = fetch_quotes or fetch_yahoo_quotes
    by_ticker = {format_yf_ticker(s): s for s in sorted(set(symbols))}
    tickers = list(by_ticker)
    calendar: Dict[str, Dict[str, Any]] = {}
    ok = fails = 0
    for i in range(0, len(tickers), batch):
        if fails >= 2 and not ok:
            break
        try:
            quotes = fetch_quotes(tickers[i:i + batch])
        except Exception as exc:
            log.debug("Yahoo earnings dates failed: %s", exc)
            fails += 1
            continue
        ok += 1
        for q in quotes or []:
            sym, ts = by_ticker.get(str(q.get("symbol") or "").upper()), q.get("earningsTimestampStart")
            if not sym or not ts:
                continue
            when = dt.datetime.fromtimestamp(float(ts), ET)
            if when.date() < now_date:
                continue
            if q.get("isEarningsDateEstimate"):
                calendar[sym] = {"date": when.date().isoformat(), "time": None, "est": True}
            else:
                label = "BMO" if when.time() < dt.time(9, 30) else "AMC" if when.hour >= 16 else None
                calendar[sym] = {"date": when.date().isoformat(), "time": label}
    if not calendar or fails > ok:
        log.warning("Yahoo earnings dates unavailable; using the stored dates or Nasdaq's calendar.")
        return None
    log.info("Earnings dates from Yahoo: %d of %d stocks.", len(calendar), len(tickers))
    return calendar


EARNINGS_FILE = Path(__file__).resolve().parent / "universe" / "earnings_dates.json"
EARNINGS_FILE_MAX_AGE_DAYS = 14


def _load_stored_earnings(now_date: dt.date, path: Path = EARNINGS_FILE) -> Optional[Dict[str, Dict[str, Any]]]:
    """Upcoming dates saved by ``scripts/refresh_market_info.py``; None when missing or older than two weeks."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        age = (now_date - dt.date.fromisoformat(saved["updated"])).days
        calendar = {s: v for s, v in saved["calendar"].items() if v["date"] >= now_date.isoformat()}
    except Exception:
        return None
    if age > EARNINGS_FILE_MAX_AGE_DAYS or not calendar:
        log.warning("Stored earnings dates are %d days old; run scripts/refresh_market_info.py.", age)
        return None
    log.info("Earnings dates: using %d stored on %s.", len(calendar), saved["updated"])
    return calendar


def _earnings_within(calendar: Dict[str, Dict[str, Any]], symbols: Iterable[str], now_date: dt.date,
                     warn_days: int = 7) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for sym in symbols:
        info = calendar.get(sym)
        if not info or not info.get("date"):
            continue
        try:
            ed = dt.date.fromisoformat(str(info["date"])[:10])
        except ValueError:
            continue
        delta = (ed - now_date).days
        if 0 <= delta <= warn_days:
            out[sym] = {"date": ed.isoformat(), "days": delta, "time": info.get("time")}
            if info.get("est"):
                out[sym]["est"] = True
    return out


def _resolve_earnings_map(
    symbols: Sequence[str],
    cache_dir: Optional[Path],
    provider: Any,
    now_date: dt.date,
    warn_days: int = 7,
    max_lookups: int = 160,
    calendar: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Flag symbols reporting earnings within ``warn_days``.

    Uses ``calendar`` (Yahoo or Nasdaq) when one was read; otherwise per-symbol yfinance lookups cached in
    ``cache/earnings.json`` (these fail on GitHub-hosted runners, where Yahoo rejects company-info requests).
    """
    if calendar is not None:
        return _earnings_within(calendar, symbols, now_date, warn_days)
    raw_cache: Dict[str, Dict[str, Any]] = {}
    cache_file = (cache_dir / "earnings.json") if cache_dir is not None else None
    if cache_file is not None and cache_file.exists():
        try:
            loaded = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw_cache = {str(k).upper(): v for k, v in loaded.items() if isinstance(v, dict)}
        except Exception:
            raw_cache = {}

    today_str = now_date.isoformat()
    stale = [s for s in symbols if raw_cache.get(s, {}).get("checked") != today_str]
    if stale and isinstance(provider, (YFinanceProvider, AlpacaProvider)):
        try:
            import yfinance as yf
        except Exception:
            yf = None  # type: ignore[assignment]
        if yf is not None:
            dirty = False
            for sym in stale[:max_lookups]:
                edate_str: Optional[str] = None
                try:
                    cal = yf.Ticker(format_yf_ticker(sym)).calendar
                    if isinstance(cal, dict):
                        raw_dates = cal.get("Earnings Date")
                        if isinstance(raw_dates, (list, tuple)) and raw_dates:
                            cand = pd.Timestamp(raw_dates[0]).date()
                            edate_str = cand.isoformat()
                        elif raw_dates is not None:
                            edate_str = pd.Timestamp(raw_dates).date().isoformat()
                except Exception:
                    edate_str = None
                raw_cache[sym] = {"checked": today_str, "date": edate_str}
                dirty = True
            if dirty and cache_file is not None:
                try:
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    cache_file.write_text(json.dumps(raw_cache, indent=2, sort_keys=True), encoding="utf-8")
                except Exception:
                    pass

    out: Dict[str, Dict[str, Any]] = {}
    for sym in symbols:
        d_str = raw_cache.get(sym, {}).get("date")
        if not d_str:
            continue
        try:
            ed = dt.date.fromisoformat(str(d_str)[:10])
            delta = (ed - now_date).days
            if 0 <= delta <= warn_days:
                out[sym] = {"date": ed.isoformat(), "days": delta}
        except Exception:
            continue
    return out


MARKET_INDEXES = (("SPY", "S&P 500"), ("QQQ", "Nasdaq-100"))


def _index_trend(provider: Any, symbol: str, lookback_days: int = 420) -> Optional[Dict[str, Any]]:
    try:
        df = provider.fetch_ohlcv(symbol, "1d", lookback_days=lookback_days, refresh_cache=False)
    except Exception as exc:
        log.debug("Market check: no daily bars for %s: %s", symbol, exc)
        return None
    if df is None or len(df) < 50:
        return None
    close = df["close"].astype(float)
    last = float(close.iloc[-1])
    sma50 = float(close.tail(50).mean())
    sma200 = float(close.tail(200).mean()) if len(close) >= 200 else None
    prev = float(close.iloc[-2]) if len(close) >= 2 else None
    return {
        "close": round(last, 2),
        "as_of": str(pd.Timestamp(df.index[-1]).date()),
        "change_pct": round((last / prev - 1.0) * 100.0, 2) if prev else None,
        "sma50": round(sma50, 2),
        "sma200": round(sma200, 2) if sma200 is not None else None,
        "vs_sma50_pct": round((last / sma50 - 1.0) * 100.0, 2),
        "vs_sma200_pct": round((last / sma200 - 1.0) * 100.0, 2) if sma200 else None,
        "above_sma50": last > sma50,
        "above_sma200": (last > sma200) if sma200 is not None else None,
    }


def market_state(spy: Optional[Dict[str, Any]], breadth_pct: Optional[float]) -> Optional[str]:
    """HEALTHY: SPY above its 50- and 200-day averages and most stocks above their 21-day EMA.
    WEAK: SPY below its 200-day average, or below its 50-day with fewer than 40% of stocks above their 21-day EMA.
    CAUTION: anything in between."""
    if not spy:
        return None
    above50 = bool(spy.get("above_sma50"))
    above200 = spy.get("above_sma200")
    if above200 is False or (not above50 and breadth_pct is not None and breadth_pct < 40):
        return "WEAK"
    if above50 and above200 is not False and (breadth_pct is None or breadth_pct >= 50):
        return "HEALTHY"
    return "CAUTION"


def _market_check(provider: Any, results_by_tf: Dict[str, List[RuleEval]],
                  grouped_evals: Dict[str, Tuple[List[RuleEval], List[RuleEval], List[RuleEval]]],
                  lookback_map: Dict[str, int]) -> Dict[str, Any]:
    """Index trend (SPY/QQQ vs 50/200-day averages), breadth and how many breakouts are firing."""
    indexes = []
    for sym, label in MARKET_INDEXES:
        trend = _index_trend(provider, sym)
        if trend:
            indexes.append(dict(trend, symbol=sym, label=label))
    daily = results_by_tf.get("1d") or []
    breadth = None
    if daily:
        above = sum(1 for e in daily if float(e.ext_ema21_pct) > 0)
        breadth = {"above_ema21": above, "total": len(daily), "pct": round(above / len(daily) * 100.0, 1)}
    breakouts = {tf: len(g[0]) for tf, g in grouped_evals.items()}
    evaluated = {tf: len(results_by_tf.get(tf) or []) for tf in grouped_evals}
    spy = next((i for i in indexes if i["symbol"] == "SPY"), None)
    return {
        "state": market_state(spy, breadth["pct"] if breadth else None),
        "indexes": indexes,
        "breadth": breadth,
        "breakouts": breakouts,
        "evaluated": evaluated,
    }


def _last_prices(results_by_tf: Dict[str, List[RuleEval]]) -> Dict[str, List[Any]]:
    """Latest scanned price per symbol (1h bar if scanned, else 1d), for the browser-only My Positions view."""
    out: Dict[str, List[Any]] = {}
    for tf in ("1d", "1h"):
        for ev in results_by_tf.get(tf) or []:
            out[ev.symbol] = [round(float(ev.close), 2), pd.Timestamp(ev.timestamp).isoformat()]
    return out


def _compute_benchmark_rs_for_tf(
    provider: Any,
    symbols: Sequence[str],
    tf: str,
    lookback_days: int,
    bars_period: int = 20,
    benchmark: Optional[str] = None,
) -> Dict[str, float]:
    """Compute each symbol's 20-bar % outperformance vs the benchmark (default ``SPY``) over the same bars.

    The benchmark return is measured between the benchmark closes at (or just before) the stock's base and last
    bar timestamps, so halted/late-listed symbols are compared over the identical window.
    """
    if not symbols:
        return {}
    bench_sym = benchmark or str(CONFIG.get("backtest", {}).get("benchmark_symbol", "SPY"))
    try:
        df_n = provider.fetch_ohlcv(bench_sym, tf, lookback_days=min(int(lookback_days), 120), refresh_cache=False)
    except Exception:
        df_n = None
    if df_n is None or len(df_n) < bars_period + 1:
        return {}
    bench_close = df_n["close"].astype(float)

    def _bench_at(ts: pd.Timestamp) -> Optional[float]:
        sub = bench_close[bench_close.index <= ts]
        return float(sub.iloc[-1]) if not sub.empty else None

    rs_out: Dict[str, float] = {}
    for sym in symbols:
        try:
            df_s = provider.fetch_ohlcv(sym, tf, lookback_days=min(int(lookback_days), 120), refresh_cache=False)
            if df_s is None or len(df_s) < bars_period + 1:
                continue
            s_base = float(df_s["close"].iloc[-(bars_period + 1)])
            s_last = float(df_s["close"].iloc[-1])
            n_base = _bench_at(df_s.index[-(bars_period + 1)])
            n_last = _bench_at(df_s.index[-1])
            if s_base > 0 and n_base and n_last and n_base > 0:
                rs_out[sym] = round(((s_last / s_base - 1.0) - (n_last / n_base - 1.0)) * 100.0, 2)
        except Exception:
            continue
    return rs_out


def compute_signal_outcomes(
    csv_path: Path,
    recent_rows: List[Dict[str, str]],
    provider: Any,
    lookback_map: Dict[str, int],
    max_eval: int = 150,
    cfg: Dict[str, Any] = CONFIG,
) -> Dict[str, Any]:
    """Measure post-trigger forward returns (+1/+3/+5/+10 bars & 7-day forward test ledger) for logged signals."""
    horizons = (1, 3, 5, 10)
    empty_payload: Dict[str, Any] = {
        "evaluated_signals": 0,
        "overall": {
            "count": 0,
            "win_rate_5b_pct": None,
            "avg_ret_5b_pct": None,
            "med_ret_5b_pct": None,
            "avg_mdd_10b_pct": None,
            "win_rate_7d_pct": None,
            "avg_gain_7d_pct": None,
            "avg_peak_7d_pct": None,
            "target_hits": 0,
            "sl_hits": 0,
        },
        "by_timeframe": {},
        "forward_trades": [],
    }
    if not csv_path.exists():
        return empty_payload
    try:
        with csv_path.open("r", encoding="utf-8", errors="ignore", newline="") as fh:
            all_rows = list(csv.DictReader(fh))
    except Exception:
        return empty_payload

    dedup: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    for r in all_rows:
        ts = str(r.get("timestamp", "")).strip()
        tf = str(r.get("timeframe", "")).strip().lower()
        sym = str(r.get("symbol", "")).strip().upper()
        if not ts or not sym or tf not in ("1w", "1d", "1h", "15m"):
            continue
        conf = str(r.get("confirmed", "")).strip().lower()
        if conf == "faded":
            continue
        k = (ts, tf, sym)
        prev = dedup.get(k)
        if prev is None or conf == "true":
            dedup[k] = r

    candidates = list(dedup.values())[-max_eval:]
    df_cache: Dict[Tuple[str, str], pd.DataFrame] = {}
    outcomes_by_key: Dict[Tuple[str, str, str], Dict[str, Optional[float]]] = {}
    stats_bucket: Dict[str, Dict[str, List[float]]] = {}
    forward_trades: List[Dict[str, Any]] = []
    gains_7d_all: List[float] = []
    peaks_7d_all: List[float] = []
    wins_7d_all: List[int] = []
    target_hits_cnt = 0
    sl_hits_cnt = 0

    def _get_bars(sym_k: str, tf_k: str) -> pd.DataFrame:
        ck = (sym_k, tf_k)
        if ck not in df_cache:
            try:
                lb = int(lookback_map.get(tf_k, 300))
                df_cache[ck] = provider.fetch_ohlcv(sym_k, tf_k, lookback_days=lb, refresh_cache=False)
            except Exception:
                df_cache[ck] = pd.DataFrame()
        return df_cache[ck]

    for r in candidates:
        sym = str(r.get("symbol", "")).strip().upper()
        tf = str(r.get("timeframe", "")).strip().lower()
        ts_raw = str(r.get("timestamp", "")).strip()
        df = _get_bars(sym, tf)
        if df is None or df.empty:
            continue
        try:
            sig_ts = pd.Timestamp(ts_raw)
            if sig_ts.tzinfo is None:
                sig_ts = sig_ts.tz_localize(ET)
            else:
                sig_ts = sig_ts.tz_convert(ET)
            if tf in ("1d", "1w"):
                sig_ts = sig_ts.normalize()
            pos = int(df.index.searchsorted(sig_ts))
            if pos >= len(df):
                continue
            max_gap_s = 86400 * 7 if tf == "1w" else (86400 * 2 if tf == "1d" else 7200)
            if abs((df.index[pos] - sig_ts).total_seconds()) > max_gap_s:
                continue
            entry_px = float(r.get("close") or 0.0)
            if entry_px <= 0:
                entry_px = float(df["close"].iloc[pos])
            if entry_px <= 0:
                continue
        except Exception:
            continue

        row_res: Dict[str, Optional[float]] = {}
        bkt = stats_bucket.setdefault(tf, {f"{h}b": [] for h in horizons} | {"mdd10b": []})
        for h in horizons:
            if pos + h < len(df):
                ret_h = (float(df["close"].iloc[pos + h]) / entry_px - 1.0) * 100.0
                row_res[f"ret_{h}b_pct"] = round(ret_h, 2)
                bkt[f"{h}b"].append(ret_h)
        if pos + 1 < len(df):
            fwd_lows = df["low"].iloc[pos + 1 : pos + 11]
            if not fwd_lows.empty:
                mdd = (float(fwd_lows.min()) / entry_px - 1.0) * 100.0
                bkt["mdd10b"].append(mdd)
            row_res["ret_latest_pct"] = round((float(df["close"].iloc[-1]) / entry_px - 1.0) * 100.0, 2)
        outcomes_by_key[(ts_raw, tf, sym)] = row_res

        # 7-Day Forward Testing Trade Record: SL from coil low at trigger, 2R Target, track 7 sessions after BO date
        coil_win = int((cfg.get("timeframes") or {}).get(tf, {}).get("coil_bars", 10))
        coil_slice = df.iloc[max(0, pos - coil_win) : pos]
        sl_px = float(coil_slice["low"].min()) if not coil_slice.empty else float(df["low"].iloc[pos])
        if sl_px <= 0 or sl_px >= entry_px:
            fallback_slice = df.iloc[max(0, pos - 5) : pos + 1]
            sl_px = float(fallback_slice["low"].min()) if not fallback_slice.empty else round(entry_px * 0.96, 2)
            if sl_px >= entry_px:
                sl_px = round(entry_px * 0.96, 2)
        risk_ps = max(0.01, entry_px - sl_px)
        target_px = round(entry_px + 2.0 * risk_ps, 2)
        risk_pct = round((entry_px - sl_px) / entry_px * 100.0, 2)

        df_daily = _get_bars(sym, "1d") if tf != "1d" else df
        sig_date = sig_ts.date()
        after_cutoff = sig_date + dt.timedelta(days=4 - sig_date.weekday()) if tf == "1w" else sig_date
        if df_daily is not None and not df_daily.empty:
            fwd_after = df_daily[df_daily.index.date > after_cutoff].iloc[:7]
            days_tracked = len(fwd_after)
            seq_bars = fwd_after
        else:
            # Fallback to intraday sessions if 1d frame unavailable
            after_intra = df[df.index.date > after_cutoff]
            dates_uniq = list(dict.fromkeys(after_intra.index.date))[:7]
            days_tracked = len(dates_uniq)
            seq_bars = after_intra[after_intra.index.map(lambda ts_i: ts_i.date() in set(dates_uniq))]

        gain_7d_pct: Optional[float] = None
        peak_7d_pct: Optional[float] = None
        dd_7d_pct: Optional[float] = None
        hit_status = "PENDING" if days_tracked == 0 else (f"TRACKING {days_tracked}/7" if days_tracked < 7 else "CLOSED 7D")
        hit_day: Optional[int] = None

        if seq_bars is not None and not seq_bars.empty:
            max_h = float(seq_bars["high"].max())
            min_l = float(seq_bars["low"].min())
            end_c = float(seq_bars["close"].iloc[-1])
            gain_7d_pct = round((end_c / entry_px - 1.0) * 100.0, 2)
            peak_7d_pct = round((max_h / entry_px - 1.0) * 100.0, 2)
            dd_7d_pct = round((min_l / entry_px - 1.0) * 100.0, 2)

            seen_dates: List[dt.date] = []
            for bar_t, bar_r in seq_bars.iterrows():
                bdate = bar_t.date()
                if bdate not in seen_dates:
                    seen_dates.append(bdate)
                day_num = len(seen_dates)
                bh = float(bar_r["high"])
                bl = float(bar_r["low"])
                if bl <= sl_px and bh >= target_px:
                    hit_status = "SL HIT"
                    hit_day = day_num
                    sl_hits_cnt += 1
                    break
                if bh >= target_px:
                    hit_status = "TARGET HIT"
                    hit_day = day_num
                    target_hits_cnt += 1
                    break
                if bl <= sl_px:
                    hit_status = "SL HIT"
                    hit_day = day_num
                    sl_hits_cnt += 1
                    break

            gains_7d_all.append(gain_7d_pct)
            peaks_7d_all.append(peak_7d_pct)
            wins_7d_all.append(1 if (hit_status == "TARGET HIT" or (hit_status != "SL HIT" and gain_7d_pct > 0)) else 0)
        elif pos + 1 < len(df):
            # Same-day intraday bars after trigger
            same_day_after = df.iloc[pos + 1 :]
            if not same_day_after.empty:
                gain_7d_pct = round((float(same_day_after["close"].iloc[-1]) / entry_px - 1.0) * 100.0, 2)
                peak_7d_pct = round((float(same_day_after["high"].max()) / entry_px - 1.0) * 100.0, 2)
                dd_7d_pct = round((float(same_day_after["low"].min()) / entry_px - 1.0) * 100.0, 2)
                gains_7d_all.append(gain_7d_pct)
                peaks_7d_all.append(peak_7d_pct)

        forward_trades.append(
            {
                "symbol": sym,
                "timeframe": tf,
                "timestamp": ts_raw,
                "date": sig_date.isoformat(),
                "price": round(entry_px, 2),
                "sl": round(sl_px, 2),
                "target": target_px,
                "risk_pct": risk_pct,
                "gain_7d_pct": gain_7d_pct,
                "peak_7d_pct": peak_7d_pct,
                "dd_7d_pct": dd_7d_pct,
                "days_tracked": int(days_tracked),
                "hit_day": hit_day,
                "outcome": hit_status,
                "confirmed": str(r.get("confirmed", "True")).strip(),
            }
        )

    for row in recent_rows:
        k = (
            str(row.get("timestamp", "")).strip(),
            str(row.get("timeframe", "")).strip().lower(),
            str(row.get("symbol", "")).strip().upper(),
        )
        res = outcomes_by_key.get(k)
        if res:
            if res.get("ret_5b_pct") is not None:
                row["ret_5b_pct"] = f"{res['ret_5b_pct']:.2f}"
            if res.get("ret_latest_pct") is not None:
                row["ret_latest_pct"] = f"{res['ret_latest_pct']:.2f}"

    by_tf_out: Dict[str, Any] = {}
    all_5b: List[float] = []
    all_mdd: List[float] = []
    for tf, bkt in stats_bucket.items():
        hz_out: Dict[str, Any] = {}
        for h in horizons:
            vals = bkt[f"{h}b"]
            if not vals:
                continue
            wins = sum(1 for v in vals if v > 0)
            hz_out[f"{h}b"] = {
                "count": len(vals),
                "win_rate_pct": round(wins / len(vals) * 100.0, 1),
                "avg_ret_pct": round(statistics.mean(vals), 2),
                "med_ret_pct": round(statistics.median(vals), 2),
            }
        all_5b.extend(bkt["5b"])
        all_mdd.extend(bkt["mdd10b"])
        by_tf_out[tf] = {
            "count": max((v["count"] for v in hz_out.values()), default=0),
            "horizons": hz_out,
            "avg_mdd_10b_pct": round(statistics.mean(bkt["mdd10b"]), 2) if bkt["mdd10b"] else None,
        }

    overall = {
        "count": len(outcomes_by_key),
        "win_rate_5b_pct": round(sum(1 for v in all_5b if v > 0) / len(all_5b) * 100.0, 1) if all_5b else None,
        "avg_ret_5b_pct": round(statistics.mean(all_5b), 2) if all_5b else None,
        "med_ret_5b_pct": round(statistics.median(all_5b), 2) if all_5b else None,
        "avg_mdd_10b_pct": round(statistics.mean(all_mdd), 2) if all_mdd else None,
        "win_rate_7d_pct": round(sum(wins_7d_all) / len(wins_7d_all) * 100.0, 1) if wins_7d_all else None,
        "avg_gain_7d_pct": round(statistics.mean(gains_7d_all), 2) if gains_7d_all else None,
        "avg_peak_7d_pct": round(statistics.mean(peaks_7d_all), 2) if peaks_7d_all else None,
        "target_hits": target_hits_cnt,
        "sl_hits": sl_hits_cnt,
    }
    forward_trades.sort(key=lambda x: (x["timestamp"], x["symbol"]), reverse=True)
    return {
        "evaluated_signals": len(outcomes_by_key),
        "overall": overall,
        "by_timeframe": by_tf_out,
        "forward_trades": forward_trades,
    }


def _read_recent_signals(csv_path: Path, limit: int = DEFAULT_SIGNALS_TAIL) -> List[Dict[str, str]]:
    if not csv_path.exists():
        return []
    try:
        with csv_path.open("r", encoding="utf-8", errors="ignore", newline="") as fh:
            rows = list(csv.DictReader(fh))
        return list(reversed(rows[-limit:]))
    except Exception as exc:
        log.warning("Could not read %s: %s", csv_path, exc)
        return []


def prefilter_extended_universe(
    provider: Any,
    symbols: List[str],
    universe_tags: Dict[str, str],
    universe_counts: Dict[str, int],
    cfg: Dict[str, Any],
    refresh_cache: bool = False,
) -> Tuple[List[str], Dict[str, int]]:
    """Drop NYSE / Nasdaq-listed / mid-small names that fail the price & dollar-volume gate before the full scan.

    Only daily bars are downloaded for these, so hourly/weekly data is fetched just for names that can
    qualify (keeps hourly CI runs fast). S&P 500 / Nasdaq-100 names are left to the scan's own gate.
    """
    liq = cfg.get("liquidity") or {}
    extra = [s for s in symbols if universe_tags.get(s) in ("NYSE", "NASDAQ", "MidSmall")]
    if not extra or not liq.get("enabled", False):
        return symbols, universe_counts
    try:
        provider.prefetch_scan(extra, ["1d"], cfg["lookback_days"], refresh_cache=refresh_cache)
    except Exception as exc:
        log.warning("Daily prefetch for extended universe failed (%s); filtering per symbol", exc)
    now = now_et()
    drop: Set[str] = set()
    for sym in extra:
        try:
            daily = provider.fetch_ohlcv(sym, "1d", lookback_days=int(cfg["lookback_days"]["1d"]), refresh_cache=False)
        except Exception:
            daily = None
        if daily is None or daily.empty:
            drop.add(sym)
            continue
        ok, _ = check_liquidity(drop_open_bar(daily, "1d", now=now, cfg=cfg), cfg)
        if not ok:
            drop.add(sym)
    kept = [s for s in symbols if s not in drop]
    counts = dict(universe_counts)
    counts["ExtendedLiquid"] = len(extra) - len(drop)
    counts["ExtendedDropped"] = len(drop)
    for tag in ("NYSE", "NASDAQ"):
        counts[f"Liquid{tag}"] = sum(1 for s in extra if universe_tags.get(s) == tag and s not in drop)
    counts["TotalUnique"] = len(kept)
    log.info(
        "Extended universe: %d of %d NYSE/Nasdaq-listed/mid-small names pass price >= $%.2f and avg $vol >= $%.0fM",
        len(extra) - len(drop), len(extra), float(liq.get("min_price", 0)), float(liq.get("min_avg_dollar_volume", 0)) / 1e6,
    )
    return kept, counts


def run_export(
    output_dir: Path,
    base_dir: Optional[Path] = None,
    timeframes: Sequence[str] = DEFAULT_TIMEFRAMES,
    include_midsmall: bool = False,
    explicit_symbols: Optional[Sequence[str]] = None,
    closed_only: bool = False,
    refresh_cache: bool = False,
    bars_to_show: int = DEFAULT_CHART_BARS,
    near_miss_limit: int = DEFAULT_NEAR_MISS_LIMIT,
    provider: Optional[Any] = None,
    provider_name: str = "yfinance",
    include_nyse: bool = False,
    min_price: Optional[float] = None,
    include_nasdaq: bool = False,
) -> Dict[str, Any]:
    """Execute scan and write ``summary.json`` + ``charts/<SYMBOL>.json`` into ``output_dir``."""
    root = base_dir or Path(__file__).resolve().parent
    output_dir = Path(output_dir)
    charts_dir = output_dir / "charts"
    output_dir.mkdir(parents=True, exist_ok=True)
    charts_dir.mkdir(parents=True, exist_ok=True)

    symbols, universe_tags, universe_counts = resolve_export_universe(
        base_dir=root,
        include_midsmall=include_midsmall,
        explicit_symbols=explicit_symbols,
        include_nyse=include_nyse,
        include_nasdaq=include_nasdaq,
    )

    cfg = copy.deepcopy(CONFIG)
    if min_price is not None:
        cfg["liquidity"]["min_price"] = float(min_price)
    cache_dir: Optional[Path] = root / str(cfg.get("cache_dir", "cache"))
    if provider is None:
        if provider_name == "alpaca":
            provider = AlpacaProvider(cache_dir=cache_dir, cache_format=str(cfg.get("cache_format", "parquet")))
            provider.prepare(symbols)
        else:
            provider = YFinanceProvider(
                cache_dir=cache_dir,
                cache_format=str(cfg.get("cache_format", "parquet")),
                batch_size=40,
            )

    prev_summary_keys: Set[Tuple[str, str, str]] = set()
    prev_daily_summary_date = ""
    summary_path = output_dir / "summary.json"
    if summary_path.exists():
        try:
            old_sum = json.loads(summary_path.read_text(encoding="utf-8"))
            prev_daily_summary_date = str(old_sum.get("daily_summary_date", ""))
            for prev_tf, tf_obj in (old_sum.get("results") or {}).items():
                for row in tf_obj.get("breakouts") or []:
                    prev_summary_keys.add((str(prev_tf), str(row.get("symbol", "")), str(row.get("timestamp", ""))))
        except Exception:
            prev_summary_keys = set()

    tf_list = [tf for tf in timeframes if tf in ("1w", "1d", "1h", "15m")] or list(DEFAULT_TIMEFRAMES)
    symbols, universe_counts = prefilter_extended_universe(provider, symbols, universe_tags, universe_counts, cfg, refresh_cache)
    scan_stats: Dict[str, Any] = {}
    t0 = time.monotonic()
    results_by_tf, no_data_symbols, skipped_short, invalid_symbols, saw_today_bar = run_scan_once(
        provider=provider,
        symbols=symbols,
        timeframes=tf_list,
        cfg=cfg,
        refresh_cache=refresh_cache,
        closed_only=closed_only,
        volume_mode=False,
        stats_out=scan_stats,
    )
    elapsed_s = time.monotonic() - t0

    now = now_et()
    generated_at = now.strftime("%Y-%m-%d %H:%M ET")
    generated_at_utc = now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    generated_iso = now.isoformat()
    # Calendar holidays are known up front; the bar check also catches unscheduled closures.
    is_holiday = (not is_trading_day(now.date())) and now.weekday() < 5
    if not is_holiday:
        is_holiday = bool(
            now.weekday() < 5
            and now.time() >= dt.time(10, 0)
            and not saw_today_bar
            and int(scan_stats.get("fetch_successes", 0)) > 0
        )

    confluence_by_tf: Dict[str, Dict[str, str]] = {
        tf: compute_confluence_map(results_by_tf, current_tf=tf) for tf in tf_list
    }

    lookback_map = dict(cfg.get("lookback_days", {"15m": 60, "1h": 180, "1d": 500, "1w": 1800}))
    grouped_evals: Dict[str, Tuple[List[RuleEval], List[RuleEval], List[RuleEval]]] = {}
    chart_targets: Set[str] = set()
    eval_lookup: Dict[str, Dict[str, RuleEval]] = {}
    all_evals_flat: List[RuleEval] = []
    new_breakouts_for_alert: List[RuleEval] = []
    evaluated_symbols_set: Set[str] = set()
    rs_by_tf: Dict[str, Dict[str, float]] = {}

    for tf in tf_list:
        evals = results_by_tf.get(tf, [])
        all_evals_flat.extend(evals)
        for ev in evals:
            eval_lookup.setdefault(ev.symbol, {})[tf] = ev
            evaluated_symbols_set.add(ev.symbol)

        breakouts = [e for e in evals if e.passed_required]
        breakouts.sort(
            key=lambda e: (not e.is_tight_coil, -e.quality_score, -e.pct_change, e.symbol)
        )
        for bk in breakouts:
            if (tf, bk.symbol, str(bk.timestamp)) not in prev_summary_keys:
                new_breakouts_for_alert.append(bk)

        watchlist = [e for e in evals if not e.passed_required and e.is_coiling_watchlist]
        watchlist.sort(
            key=lambda e: (
                not e.is_tight_coil,
                -e.readiness_score,
                e.dist_to_breakout_pct,
                -e.quality_score,
                e.symbol,
            )
        )

        near_misses = [e for e in evals if not e.passed_required and not e.is_coiling_watchlist]
        near_misses.sort(key=lambda e: (len(e.failed_rules), -e.quality_score, e.symbol))
        near_misses = near_misses[:near_miss_limit]

        grouped_evals[tf] = (breakouts, watchlist, near_misses)
        tf_syms = [e.symbol for e in (breakouts + watchlist + near_misses)]
        chart_targets.update(tf_syms)
        rs_by_tf[tf] = _compute_benchmark_rs_for_tf(provider, tf_syms, tf, int(lookback_map.get(tf, 180)))

    # Volume-event pullbacks (daily): scanned over every stock with daily data, charted like scanner rows.
    pullback_setups: List[Dict[str, Any]] = []
    try:
        daily_syms = sorted({ev.symbol for ev in results_by_tf.get("1d", [])})
        pullback_setups = pullback_scan.scan(provider, daily_syms, now, int(lookback_map.get("1d", 500)), cfg)
        chart_targets.update(r["symbol"] for r in pullback_setups)
        log.info("Pullback scan: %d setups (%d triggered) from %d stocks", len(pullback_setups),
                 sum(1 for r in pullback_setups if r["status"] == "TRIGGERED"), len(daily_syms))
    except Exception as exc:
        log.warning("Pullback scan failed: %s", exc)
    base_setups: List[Dict[str, Any]] = []
    try:
        base_setups = pullback_scan.scan(provider, sorted({ev.symbol for ev in results_by_tf.get("1d", [])}), now,
                                         int(lookback_map.get("1d", 500)), cfg, scanner=pullback_scan.scan_base_symbol)
        chart_targets.update(r["symbol"] for r in base_setups)
        log.info("Base pullback scan: %d setups (%d triggered)", len(base_setups),
                 sum(1 for r in base_setups if r["status"] == "TRIGGERED"))
    except Exception as exc:
        log.warning("Base pullback scan failed: %s", exc)
    base2_setups: List[Dict[str, Any]] = []
    try:
        base2_setups = pullback_scan.scan(provider, sorted({ev.symbol for ev in results_by_tf.get("1d", [])}), now,
                                          int(lookback_map.get("1d", 500)), cfg,
                                          scanner=pullback_scan.scan_base_v2_symbol)
        chart_targets.update(r["symbol"] for r in base2_setups)
        log.info("Base pullback v2 scan: %d setups (%d touching, %d triggered)", len(base2_setups),
                 sum(1 for r in base2_setups if r["status"] == "TOUCHING"),
                 sum(1 for r in base2_setups if r["status"] == "TRIGGERED"))
    except Exception as exc:
        log.warning("Base pullback v2 scan failed: %s", exc)
    cup_setups: List[Dict[str, Any]] = []
    ranks: Dict[str, float] = {}
    try:
        # The cup scan needs about two years of daily bars: top the cache up in batches first.
        if isinstance(provider, (YFinanceProvider, AlpacaProvider)):
            provider.prefetch_scan(sorted({ev.symbol for ev in results_by_tf.get("1d", [])}), ["1d"],
                                   {"1d": pullback_scan.CUP_LOOKBACK_DAYS})
        cup_syms = sorted({ev.symbol for ev in results_by_tf.get("1d", [])})
        cup_lb = max(int(lookback_map.get("1d", 500)), pullback_scan.CUP_LOOKBACK_DAYS)
        # v2: relative-strength rank across every scanned stock; cups need a rank of 70+.
        ranks = pullback_scan.rs_ranks(provider, cup_syms, now, cup_lb, cfg)
        log.info("RS ranks for %d stocks", len(ranks))
        cup_setups = pullback_scan.scan(
            provider, cup_syms, now, cup_lb, cfg,
            scanner=lambda df, sym, now_, cfg_: pullback_scan.scan_cup_symbol(df, sym, now_, cfg_,
                                                                              rs_rank=ranks.get(sym, -1.0)))
        chart_targets.update(r["symbol"] for r in cup_setups)
        log.info("Base cup scan: %d setups (%d near the rim, %d broke out, %d triggered)", len(cup_setups),
                 sum(1 for r in cup_setups if r["status"] == "NEAR_RIM"),
                 sum(1 for r in cup_setups if r["status"] in ("BROKE_OUT", "IN_ZONE")),
                 sum(1 for r in cup_setups if r["status"] == "TRIGGERED"))
    except Exception as exc:
        log.warning("Base cup scan failed: %s", exc)
    # Momentum watchlist: charts to review only (no entries, ledger or alerts). Reuses the cup scan's RS ranks.
    momentum_rows: List[Dict[str, Any]] = []
    try:
        momentum_rows = momentum_watchlist.scan(
            provider, sorted({ev.symbol for ev in results_by_tf.get("1d", [])}), now,
            int(lookback_map.get("1d", 500)), cfg, rs_ranks=ranks)
        chart_targets.update(r["symbol"] for r in momentum_rows)
        log.info("Momentum watchlist: %d stocks (%d tight)", len(momentum_rows),
                 sum(1 for r in momentum_rows if r["status"] == "TIGHT"))
    except Exception as exc:
        log.warning("Momentum watchlist scan failed: %s", exc)

    sector_map = _resolve_sectors(sorted(chart_targets), cache_dir, provider)
    high_52w_map = _resolve_high52w_map(provider, sorted(chart_targets), lookback_days=int(lookback_map.get("1d", 365)))
    # Only with a live data provider (tests use stub providers and must stay offline).
    earnings_calendar: Optional[Dict[str, Dict[str, Any]]] = None
    earnings_source = "yfinance"
    if isinstance(provider, (YFinanceProvider, AlpacaProvider)):
        earnings_calendar, earnings_source = _fetch_yahoo_earnings_calendar(set(universe_tags) | chart_targets, now.date()), "yahoo"
        if earnings_calendar is None:  # Yahoo turns away GitHub's servers
            earnings_calendar, earnings_source = _load_stored_earnings(now.date()), "stored"
        if earnings_calendar is None:
            earnings_calendar = _fetch_nasdaq_earnings_calendar(now.date(), cache_dir)
            earnings_source = "nasdaq" if earnings_calendar is not None else "yfinance"

    def earnings_known(sym: str) -> bool:
        """Nasdaq lists every report by day, so a missing stock has none soon; from Yahoo it means "unknown"."""
        return earnings_calendar is not None and (earnings_source == "nasdaq" or sym in earnings_calendar)

    earnings_map = _resolve_earnings_map(sorted(chart_targets), cache_dir, provider, now.date(),
                                         calendar=earnings_calendar)
    # Option-chain quality (weekly expirations + open interest) for every listed stock; offline in tests.
    options_map: Dict[str, Dict[str, Any]] = {}
    try:
        live = isinstance(provider, (YFinanceProvider, AlpacaProvider))
        options_map = options_check.resolve_options_map(
            sorted(chart_targets), root / str(cfg.get("options_quality_json", "options_quality.json")), now.date(),
            fetch=options_check.fetch_chain if live else (lambda sym, day: None))
    except Exception as exc:
        log.warning("Options check failed: %s", exc)
    try:
        market_check = _market_check(provider, results_by_tf, grouped_evals, lookback_map)
    except Exception as exc:
        log.warning("Market check failed: %s", exc)
        market_check = {}

    lower_bk_map: Dict[str, List[RuleEval]] = {}
    for ltf in ("15m", "1h"):
        for ev_l in grouped_evals.get(ltf, ([], [], []))[0]:
            lower_bk_map.setdefault(ev_l.symbol, []).append(ev_l)
    early_entry_map: Dict[str, List[str]] = {}
    early_entries: List[Dict[str, Any]] = []
    for ev_w in grouped_evals.get("1d", ([], [], []))[1]:
        hits = lower_bk_map.get(ev_w.symbol, [])
        if not hits:
            continue
        tfs_hit = [h.timeframe for h in hits]
        early_entry_map[ev_w.symbol] = tfs_hit
        lead = hits[0]
        h52 = high_52w_map.get(ev_w.symbol)
        early_entries.append(
            {
                "symbol": ev_w.symbol,
                "universe": universe_tags.get(ev_w.symbol, "US"),
                "sector": sector_map.get(ev_w.symbol, "Other"),
                "trigger_tf": lead.timeframe,
                "trigger_tfs": tfs_hit,
                "close": round(float(lead.close), 2),
                "trigger_level": round(float(lead.breakout_level), 2),
                "coil_1d_trigger": round(float(ev_w.breakout_level), 2),
                "dist_1d_pct": round(float(ev_w.dist_to_breakout_pct), 2),
                "readiness_1d": int(ev_w.readiness_score),
                "is_tight_1d": bool(ev_w.is_tight_coil),
                "pct_from_52w_high": round((float(ev_w.close) / h52 - 1.0) * 100.0, 2) if (h52 and h52 > 0) else None,
                "earnings_days": (earnings_map.get(ev_w.symbol) or {}).get("days"),
            }
        )

    tf_summary: Dict[str, Any] = {}
    sector_counter: Dict[str, int] = {}
    for tf in tf_list:
        breakouts, watchlist, near_misses = grouped_evals[tf]
        cmap = confluence_by_tf[tf]
        rs_map = rs_by_tf.get(tf, {})
        b_rows = [
            eval_to_dict(
                e, universe_tags.get(e.symbol, "US"), cmap, now_dt=now, cfg=cfg,
                rs_map=rs_map, sector_map=sector_map, high_52w_map=high_52w_map,
                earnings_map=earnings_map, early_entry_map=early_entry_map,
            )
            for e in breakouts
        ]
        w_rows = [
            eval_to_dict(
                e, universe_tags.get(e.symbol, "US"), cmap, now_dt=now, cfg=cfg,
                rs_map=rs_map, sector_map=sector_map, high_52w_map=high_52w_map,
                earnings_map=earnings_map, early_entry_map=early_entry_map,
            )
            for e in watchlist
        ]
        n_rows = [
            eval_to_dict(
                e, universe_tags.get(e.symbol, "US"), cmap, now_dt=now, cfg=cfg,
                rs_map=rs_map, sector_map=sector_map, high_52w_map=high_52w_map,
                earnings_map=earnings_map, early_entry_map=early_entry_map,
            )
            for e in near_misses
        ]

        if tf == "1d" or len(tf_list) == 1:
            for row in b_rows + w_rows:
                sec = str(row.get("sector") or "Other")
                sector_counter[sec] = sector_counter.get(sec, 0) + 1

        tf_summary[tf] = {
            "evaluated": len(results_by_tf.get(tf, [])),
            "breakout_count": len(b_rows),
            "watchlist_count": len(w_rows),
            "tight_watchlist_count": sum(1 for r in w_rows if r["is_tight_coil"]),
            "near_miss_count": len(n_rows),
            "breakouts": b_rows,
            "watchlist": w_rows,
            "near_misses": n_rows,
        }

    # Append new signals & reconcile forming statuses in the site's own log (the local dashboard and
    # screener.py write signals_log.csv, which is not committed, so their scans never mix into site results).
    signals_csv = root / str(cfg.get("site_signals_log_csv", "site_signals_log.csv"))
    existing_log_keys: Set[Tuple[str, str, str]] = set()
    append_signals_log(
        signals_csv,
        evals=all_evals_flat,
        recorded_keys=existing_log_keys,
        scan_ts=now,
        cfg=cfg,
        all_evals=all_evals_flat,
    )

    if prev_summary_keys and new_breakouts_for_alert:
        alert_lines = ["🚨 US Tight-Coil Breakout Alert"]
        for bk in new_breakouts_for_alert[:12]:
            coil_tag = "TIGHT" if bk.is_tight_coil else "WIDE"
            risk_ps = max(0.0, float(bk.close) - float(bk.coil_low))
            t2r = float(bk.close) + 2.0 * risk_ps
            rvol_txt = f"{bk.rvol_ratio:.2f}x" if bk.rvol_ratio is not None else f"{bk.vol_ratio:.2f}x"
            alert_lines.append(
                f"• {bk.symbol} [{bk.timeframe.upper()} · {coil_tag}] "
                f"Close={bk.close:.2f} | Breakout={bk.breakout_level:.2f} | "
                f"Stop={bk.coil_low:.2f} | Risk={bk.risk_pct:.2f}% | 2R={t2r:.2f} | Vol={rvol_txt}"
            )
        if SITE_URL:
            alert_lines.append(f"Live Screener: {SITE_URL}")
        send_telegram_alert("\n".join(alert_lines))

    today_iso = now.strftime("%Y-%m-%d")
    daily_summary_date = prev_daily_summary_date
    if (
        prev_summary_keys
        and prev_daily_summary_date != today_iso
        and is_trading_day(now.date())
        and now >= session_bounds(now.date())[1]
        and not is_holiday
        and "1d" in grouped_evals
    ):
        b1d, w1d, _ = grouped_evals["1d"]
        wrap_lines = [f"📊 US Tight-Coil Daily Close Wrap ({today_iso})"]
        if b1d:
            wrap_lines.append(
                "🔥 1D Breakouts: " + ", ".join(f"{e.symbol} ({e.close:.1f})" for e in b1d[:8])
            )
        top_w = [e for e in w1d if e.is_tight_coil][:6]
        if top_w:
            wrap_lines.append(
                "🎯 Top Tight Coils for Tomorrow: "
                + ", ".join(f"{e.symbol} ({e.readiness_score}/4, Dist {e.dist_to_breakout_pct:.2f}%)" for e in top_w)
            )
        if SITE_URL:
            wrap_lines.append(SITE_URL)
        send_telegram_alert("\n".join(wrap_lines))
        daily_summary_date = today_iso

    # Prune old chart JSONs so repo stays small over repeated daily CI commits
    wanted_files = {f"{_safe_filename(sym)}.json" for sym in chart_targets}
    for existing in charts_dir.glob("*.json"):
        if existing.name not in wanted_files:
            try:
                existing.unlink()
            except OSError:
                pass

    exported_charts = 0
    for sym in sorted(chart_targets):
        bars_for_sym: Dict[str, pd.DataFrame] = {}
        for tf in tf_list:
            try:
                df_fb = provider.fetch_ohlcv(
                    sym, tf, lookback_days=int(lookback_map.get(tf, 180)), refresh_cache=False
                )
                if df_fb is not None and not df_fb.empty:
                    bars_for_sym[tf] = df_fb
            except Exception:
                pass

        if not bars_for_sym:
            continue

        chart_payload = build_symbol_chart_json(
            symbol=sym,
            universe_tag=universe_tags.get(sym, "US"),
            bars_by_tf=bars_for_sym,
            evals_by_tf=eval_lookup.get(sym, {}),
            confluence_by_tf=confluence_by_tf,
            cfg=cfg,
            generated_at=generated_at,
            bars_to_show=bars_to_show,
            rs_by_tf=rs_by_tf,
            sector_map=sector_map,
            high_52w_map=high_52w_map,
            earnings_map=earnings_map,
            early_entry_map=early_entry_map,
        )
        chart_path = charts_dir / f"{_safe_filename(sym)}.json"
        chart_path.write_text(json.dumps(chart_payload, separators=(",", ":")), encoding="utf-8")
        exported_charts += 1

    signals_tail = _read_recent_signals(signals_csv)
    signal_outcomes = compute_signal_outcomes(signals_csv, signals_tail, provider, lookback_map, cfg=cfg)

    # Triggered-trade ledger: one tracked trade per stock, plan frozen at trigger, next-bar entry.
    trades_view: Dict[str, Any] = {}
    try:
        breakout_rows = [dict(row, market_state=market_check.get("state"), earnings_checked=earnings_known(row["symbol"]))
                         for tf in tf_list for row in tf_summary[tf]["breakouts"] if not row.get("is_forming")]
        ledger_meta = {
            sym: {"universe": universe_tags.get(sym), "sector": sector_map.get(sym)}
            for sym in set(universe_tags) | set(sector_map)
        }
        trades_view = update_ledger(
            root / str(cfg.get("trades_ledger_json", "trades_ledger.json")),
            breakout_rows,
            provider,
            lookback_map,
            now,
            cfg=cfg,
            signals_csv=signals_csv,
            meta=ledger_meta,
            sector_resolver=lambda syms: _resolve_sectors(syms, cache_dir, provider),
        )
        if earnings_calendar is not None:
            active_syms = [t["symbol"] for t in trades_view.get("items", []) if t.get("status") in ("PENDING", "OPEN")]
            upcoming = _earnings_within(earnings_calendar, active_syms, now.date())
            for t in trades_view.get("items", []):
                if t.get("status") in ("PENDING", "OPEN") and t["symbol"] in upcoming:
                    t["earnings_next"] = upcoming[t["symbol"]]
    except Exception as exc:
        log.warning("Trade ledger update failed: %s", exc)
    pullbacks_view: Dict[str, Any] = {}
    for r in base_setups:
        r["sector"] = sector_map.get(r["symbol"], "Other")
        r["universe"] = universe_tags.get(r["symbol"], "US")
    try:
        for r in pullback_setups:
            r["sector"] = sector_map.get(r["symbol"], "Other")
            r["universe"] = universe_tags.get(r["symbol"], "US")
            r["earnings_days"] = (earnings_map.get(r["symbol"]) or {}).get("days")
        pb_trades = pullback_scan.update_pullback_ledger(
            root / str(cfg.get("pullbacks_ledger_json", "pullbacks_ledger.json")),
            pullback_setups, provider, lookback_map, now, cfg=cfg,
            meta={sym: {"universe": universe_tags.get(sym), "sector": sector_map.get(sym)}
                  for sym in {r["symbol"] for r in pullback_setups}},
        )
        pullbacks_view = {"setups": pullback_setups, "trades": pb_trades,
                          "rules": {"vol_mult": pullback_scan.EVENT_VOL_MULT,
                                    "min_gain_pct": pullback_scan.EVENT_MIN_GAIN * 100,
                                    "window": pullback_scan.EVENT_WINDOW, "ema": pullback_scan.EMA_SPAN,
                                    "target_r": tl_target_r()}}
    except Exception as exc:
        log.warning("Pullback ledger update failed: %s", exc)
        pullbacks_view = {"setups": pullback_setups}
    pullbacks_view["base_setups"] = base_setups
    for r in cup_setups:
        r["sector"] = sector_map.get(r["symbol"], "Other")
        r["universe"] = universe_tags.get(r["symbol"], "US")
    pullbacks_view["cup_setups"] = cup_setups
    try:
        pullbacks_view["cup_trades"] = pullback_scan.update_pullback_ledger(
            root / str(cfg.get("cup_pullbacks_ledger_json", "cup_pullbacks_ledger.json")),
            cup_setups, provider, lookback_map, now, cfg=cfg,
            meta={sym: {"universe": universe_tags.get(sym), "sector": sector_map.get(sym)}
                  for sym in {r["symbol"] for r in cup_setups}},
            kind="CUP",
        )
    except Exception as exc:
        log.warning("Base cup ledger update failed: %s", exc)
    try:
        pullbacks_view["base_trades"] = pullback_scan.update_pullback_ledger(
            root / str(cfg.get("base_pullbacks_ledger_json", "base_pullbacks_ledger.json")),
            base_setups, provider, lookback_map, now, cfg=cfg,
            meta={sym: {"universe": universe_tags.get(sym), "sector": sector_map.get(sym)}
                  for sym in {r["symbol"] for r in base_setups}},
            kind="BASE",
        )
    except Exception as exc:
        log.warning("Base pullback ledger update failed: %s", exc)
    for r in base2_setups:
        r["sector"] = sector_map.get(r["symbol"], "Other")
        r["universe"] = universe_tags.get(r["symbol"], "US")
        # Next earnings (up to 45 days out) so an options-grade call can be checked against its planned exit.
        r["earnings_checked"] = earnings_known(r["symbol"])
        nxt = (earnings_calendar or {}).get(r["symbol"])
        if nxt and nxt.get("date"):
            r["earnings_next_date"], r["earnings_next_time"] = nxt["date"], nxt.get("time")
            r["earnings_next_est"] = bool(nxt.get("est"))
            if r.get("call_sell_by"):
                r["earnings_before_exit"] = nxt["date"] <= r["call_sell_by"]
    pullbacks_view["base2_setups"] = base2_setups
    try:
        pullbacks_view["base2_trades"] = pullback_scan.update_pullback_ledger(
            root / str(cfg.get("base2_pullbacks_ledger_json", "base_pullbacks_v2_ledger.json")),
            base2_setups, provider, lookback_map, now, cfg=cfg,
            meta={sym: {"universe": universe_tags.get(sym), "sector": sector_map.get(sym)}
                  for sym in {r["symbol"] for r in base2_setups}},
            kind="BASE2",
        )
    except Exception as exc:
        log.warning("Base pullback v2 ledger update failed: %s", exc)
    for r in momentum_rows:
        r["sector"] = sector_map.get(r["symbol"], "Other")
        r["universe"] = universe_tags.get(r["symbol"], "US")
        info = earnings_map.get(r["symbol"]) or {}
        if info.get("days") is not None:
            r["earnings_next"] = {k: info.get(k) for k in ("date", "days", "time", "est")}
    sector_counts = [
        {"sector": sec, "count": cnt}
        for sec, cnt in sorted(sector_counter.items(), key=lambda x: (-x[1], x[0]))
        if sec != "Other"
    ]
    skipped_sym_set: Set[str] = set(no_data_symbols)
    for err_key in invalid_symbols:
        skipped_sym_set.add(err_key.split(":", 1)[0])
    for syms_list in skipped_short.values():
        for s in syms_list:
            if s not in evaluated_symbols_set:
                skipped_sym_set.add(s)
    skipped_symbols = sorted(skipped_sym_set - evaluated_symbols_set)

    summary_payload: Dict[str, Any] = {
        "generated_at_et": generated_at,
        "generated_at_utc": generated_at_utc,
        "generated_iso": generated_iso,
        "daily_summary_date": daily_summary_date,
        "market_open": bool(is_market_open(now, cfg)),
        "is_holiday": is_holiday,
        "closed_only": bool(closed_only),
        "timeframes": tf_list,
        "universe_counts": universe_counts,
        "scanned_symbols": len(symbols),
        "evaluated_count": len(evaluated_symbols_set),
        "skipped_count": len(skipped_symbols),
        "skipped_symbols": skipped_symbols,
        "chart_symbols": exported_charts,
        "error_count": len(invalid_symbols) + int(scan_stats.get("fetch_errors", 0)),
        "scan_elapsed_s": round(elapsed_s, 2),
        "sector_counts": sector_counts,
        "early_entries": early_entries,
        "signal_outcomes": signal_outcomes,
        "trades": trades_view,
        "pullbacks": pullbacks_view,
        "momentum_watchlist": momentum_rows,
        "market_check": market_check,
        "earnings_source": earnings_source,
        "options": {sym: {k: v.get(k) for k in ("rating", "weekly", "expirations_28d", "open_interest", "volume",
                                                "checked")} for sym, v in options_map.items()},
        "options_rules": {"weekly_min_expirations": options_check.WEEKLY_MIN_EXPIRATIONS,
                          "weekly_window_days": options_check.WEEKLY_WINDOW_DAYS,
                          "min_open_interest": options_check.MIN_OPEN_INTEREST},
        "last_prices": _last_prices(results_by_tf),
        "rules": build_rules_metadata(cfg),
        "results": tf_summary,
        "recent_signals": signals_tail,
    }
    summary_path.write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")

    log.info(
        "Exported summary.json + %d chart files to %s in %.2fs",
        exported_charts,
        output_dir,
        elapsed_s,
    )
    return summary_payload


def tl_target_r() -> float:
    from trade_ledger import TARGET_R

    return TARGET_R


def within_scan_window(now: dt.datetime) -> bool:
    """True on NYSE trading days from 09:40 ET until 55 minutes after the (possibly early) close."""
    now = now.astimezone(ET)
    if not is_trading_day(now.date()):
        return False
    open_dt, close_dt = session_bounds(now.date())
    return open_dt + dt.timedelta(minutes=10) <= now <= close_dt + dt.timedelta(minutes=55)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export static JSON data for Tight Coil GitHub Pages site")
    parser.add_argument("--output-dir", default="docs/data", help="Output folder (default: docs/data)")
    parser.add_argument("--timeframes", nargs="+", default=list(DEFAULT_TIMEFRAMES), help="Timeframes to scan")
    parser.add_argument("--include-midsmall", action="store_true", help="Also include S&P MidCap 400 + SmallCap 600")
    parser.add_argument("--include-nyse", action="store_true", help="Also include all NYSE-listed common stocks")
    parser.add_argument("--include-nasdaq", action="store_true",
                        help="Also include all Nasdaq-listed common stocks (beyond the Nasdaq-100)")
    parser.add_argument("--min-price", type=float, default=None,
                        help="Minimum last close for every scanned stock (default: CONFIG liquidity min_price, $5)")
    parser.add_argument("--provider", choices=["yfinance", "alpaca"], default=os.environ.get("TIGHTCOIL_PROVIDER", "yfinance"),
                        help="Market data provider (default: yfinance, or $TIGHTCOIL_PROVIDER)")
    parser.add_argument("--symbols", default="", help="Comma-separated custom symbols to export")
    parser.add_argument("--closed-only", action="store_true", help="Evaluate only closed bars")
    parser.add_argument("--refresh-cache", action="store_true", help="Bypass OHLCV cache")
    parser.add_argument("--bars", type=int, default=DEFAULT_CHART_BARS, help="Bars per timeframe in chart JSON")
    parser.add_argument(
        "--market-hours-only",
        action="store_true",
        help="Exit without scanning unless it is a US trading day between 09:40 ET and 55 minutes after the close "
        "(lets a DST-agnostic UTC cron skip off-hours runs)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    if args.market_hours_only and not within_scan_window(now_et()):
        log.info("Outside the US scan window (%s ET); skipping export.", now_et().strftime("%a %Y-%m-%d %H:%M"))
        return 0
    explicit = [s.strip() for s in args.symbols.split(",") if s.strip()] if args.symbols else None
    run_export(
        output_dir=Path(args.output_dir),
        timeframes=args.timeframes,
        include_midsmall=args.include_midsmall,
        include_nyse=args.include_nyse,
        include_nasdaq=args.include_nasdaq,
        min_price=args.min_price,
        provider_name=args.provider,
        explicit_symbols=explicit,
        closed_only=args.closed_only,
        refresh_cache=args.refresh_cache,
        bars_to_show=args.bars,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
