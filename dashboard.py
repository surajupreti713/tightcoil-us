"""Interactive Streamlit dashboard for the US Tight-Coil Momentum-Breakout Screener."""

from __future__ import annotations

import copy
import datetime as dt
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st
import streamlit.components.v1 as components
from streamlit_lightweight_charts import renderLightweightCharts

from providers import (
    ET,
    MarketDataProvider,
    fetch_midsmall_symbols,
    fetch_nasdaq_symbols,
    fetch_nyse_symbols,
    fetch_nasdaq100_symbols,
    fetch_sp500_symbols,
    now_et,
    read_symbol_lines,
)
from screener import (
    CONFIG,
    DEFAULT_SYMBOLS,
    RuleEval,
    append_signals_log,
    build_provider,
    compute_indicators,
    drop_open_bar,
    is_market_open,
    load_symbols_file,
    reconstruct_daily_asof,
    run_backtest_suite,
    run_scan_once,
)


UNIVERSE_OPTIONS: List[str] = [
    "Liquid 50 (Default)",
    "S&P 500",
    "Nasdaq-100",
    "S&P 500 + Nasdaq-100",
    "S&P 400 + 600 (Mid/Small)",
    "All NYSE-listed (slow)",
    "All Nasdaq-listed (slow)",
    "Custom List",
]

_UNIVERSE_SOURCES: Dict[str, Tuple[str, Any]] = {
    "S&P 500": ("default_sp500_file", fetch_sp500_symbols),
    "Nasdaq-100": ("default_nasdaq100_file", fetch_nasdaq100_symbols),
    "S&P 400 + 600 (Mid/Small)": ("default_midsmall_file", fetch_midsmall_symbols),
    "All NYSE-listed (slow)": ("default_nyse_file", fetch_nyse_symbols),
    "All Nasdaq-listed (slow)": ("default_nasdaq_file", fetch_nasdaq_symbols),
}


def _resolve_live_index_universe(
    path: Path,
    fetcher: Any,
    label: str,
    warnings_out: Optional[List[str]] = None,
) -> List[str]:
    """Refresh index constituents once per day; same-day file is used as cache, bundled lists as offline fallback."""
    today = now_et().date()
    is_fresh_today = False
    if path.exists():
        try:
            mtime_date = dt.datetime.fromtimestamp(path.stat().st_mtime, tz=ET).date()
            is_fresh_today = mtime_date >= today
        except Exception:
            is_fresh_today = False

    if is_fresh_today:
        return load_symbols_file(path)

    try:
        return fetcher(output_path=path)
    except Exception as exc:
        if path.exists():
            if warnings_out is not None:
                warnings_out.append(f"{label} download failed ({exc}); using cached {path.name}.")
            return load_symbols_file(path)
        if warnings_out is not None:
            warnings_out.append(f"{label} download failed ({exc}); falling back to default Liquid list.")
        return list(DEFAULT_SYMBOLS)


def resolve_universe(
    mode: str,
    custom_text: str = "",
    universe_path: Optional[Path] = None,
    warnings_out: Optional[List[str]] = None,
) -> List[str]:
    """Resolve the list of US tickers based on the UI universe selection."""
    if mode == "Custom List":
        return read_symbol_lines(custom_text)

    if mode == "S&P 500 + Nasdaq-100":
        combined: List[str] = []
        for sub_mode in ("S&P 500", "Nasdaq-100"):
            for sym in resolve_universe(sub_mode, warnings_out=warnings_out):
                if sym not in combined:
                    combined.append(sym)
        return combined

    if mode in _UNIVERSE_SOURCES:
        cfg_key, fetcher = _UNIVERSE_SOURCES[mode]
        return _resolve_live_index_universe(
            universe_path or Path(CONFIG[cfg_key]),
            fetcher,
            mode,
            warnings_out,
        )

    return list(DEFAULT_SYMBOLS)


def compute_confluence_map(
    results_by_tf: Dict[str, List[RuleEval]],
    current_tf: Optional[str] = None,
) -> Dict[str, str]:
    """Summarize active breakout/watchlist timeframes per symbol for confluence display."""
    by_sym: Dict[str, List[str]] = {}
    for tf, evs in results_by_tf.items():
        if current_tf is not None and tf == current_tf:
            continue
        for e in evs:
            if e.passed_required:
                by_sym.setdefault(e.symbol, []).append(f"{tf}:PASS")
            elif e.is_coiling_watchlist:
                by_sym.setdefault(e.symbol, []).append(f"{tf}:WATCH")
    return {sym: (", ".join(tags) if tags else "-") for sym, tags in by_sym.items()}


def evals_to_dataframe(
    evals: List[RuleEval],
    confluence_by_sym: Optional[Dict[str, str]] = None,
) -> pd.DataFrame:
    """Convert passing RuleEval items into a sorted DataFrame for display."""
    passing = [e for e in evals if e.passed_required]
    passing.sort(key=lambda e: (-e.quality_score, -int(e.is_tight_coil), e.ext_ema21_pct, -e.pct_change))
    conf_map = confluence_by_sym or {}
    rows = []
    for e in passing:
        tags = []
        if e.bonuses.get("hug_ema"):
            tags.append("HUG")
        if e.bonuses.get("flat_top"):
            tags.append("FLAT")
        if e.bonuses.get("expansion"):
            tags.append("EXP")
        if e.bonuses.get("volume"):
            tags.append("VOL")
        rows.append(
            {
                "Symbol": e.symbol,
                "Status": "Forming" if e.is_forming else "Confirmed",
                "Setup": e.setup_type.upper(),
                "Coil": "TIGHT" if e.is_tight_coil else "WIDE",
                "Close": round(e.close, 2),
                "Chg%": round(e.pct_change, 2),
                ">EMA21%": round(e.ext_ema21_pct, 2),
                "Breakout": round(e.breakout_level, 2),
                "Stop": round(e.coil_low, 2) if e.coil_low > 0 else None,
                "Risk%": round(e.risk_pct, 2) if e.coil_low > 0 else None,
                "CoilW%": round(e.coil_width_pct, 2),
                "CoilBars": e.coil_bars,
                "Contr": round(e.contraction_ratio, 2),
                "ClosePos": round(e.strong_close_ratio, 2),
                "VolX": round(e.vol_ratio, 2),
                "RVol": round(e.rvol_ratio, 2) if e.rvol_ratio is not None else None,
                "DryVol": f"{'Yes' if e.coil_dry_vol else 'No'} ({e.coil_vol_ratio:.2f}x)",
                "Score": f"{e.quality_score}/3",
                "Confluence": conf_map.get(e.symbol, "-"),
                "Bonuses": ",".join(tags) if tags else "-",
                "NEW": "NEW" if e.is_new else "",
                "BarTime": e.timestamp.strftime("%Y-%m-%d %H:%M"),
            }
        )
    return pd.DataFrame(rows)


def near_misses_to_dataframe(
    evals: List[RuleEval],
    confluence_by_sym: Optional[Dict[str, str]] = None,
) -> pd.DataFrame:
    """Convert near-miss evaluations (exactly 1 failed required rule) into a DataFrame."""
    near = [e for e in evals if len(e.failed_rules) == 1]
    near.sort(key=lambda e: (-e.quality_score, -e.readiness_score, e.failed_rules[0], e.symbol))
    conf_map = confluence_by_sym or {}
    rows = []
    for e in near:
        failed = e.failed_rules[0]
        rows.append(
            {
                "Symbol": e.symbol,
                "Status": "Forming" if e.is_forming else "Confirmed",
                "Coil": "TIGHT" if e.is_tight_coil else "WIDE",
                "Close": round(e.close, 2),
                "Chg%": round(e.pct_change, 2),
                "Score": f"{e.quality_score}/3",
                "Ready": f"{e.readiness_score}/4",
                "Failed Rule": failed,
                "Reason": e.rule_details.get(failed, ""),
                "CoilW%": round(e.coil_width_pct, 2),
                ">EMA21%": round(e.ext_ema21_pct, 2),
                "VolX": round(e.vol_ratio, 2),
                "RVol": round(e.rvol_ratio, 2) if e.rvol_ratio is not None else None,
                "Confluence": conf_map.get(e.symbol, "-"),
            }
        )
    return pd.DataFrame(rows)


def coiling_watchlist_to_dataframe(
    evals: List[RuleEval],
    confluence_by_sym: Optional[Dict[str, str]] = None,
) -> pd.DataFrame:
    """Convert pre-breakout tight-coil stocks sitting just below trigger into a DataFrame."""
    watch = [e for e in evals if e.is_coiling_watchlist]
    watch.sort(key=lambda e: (-e.readiness_score, e.dist_to_breakout_pct, e.contraction_ratio))
    conf_map = confluence_by_sym or {}
    rows = []
    for e in watch:
        rows.append(
            {
                "Symbol": e.symbol,
                "Status": "Forming" if e.is_forming else "Confirmed",
                "Ready": f"{e.readiness_score}/4",
                "Close": round(e.close, 2),
                "Trigger": round(e.breakout_level, 2),
                "Stop": round(e.coil_low, 2) if e.coil_low > 0 else None,
                "Risk%": round(e.risk_pct, 2) if e.coil_low > 0 else None,
                "Dist%": round(e.dist_to_breakout_pct, 2),
                "CoilW%": round(e.coil_width_pct, 2),
                "Contr": round(e.contraction_ratio, 2),
                ">EMA21%": round(e.ext_ema21_pct, 2),
                "DryVol": f"{'Yes' if e.coil_dry_vol else 'No'} ({e.coil_vol_ratio:.2f}x)",
                "VolX": round(e.vol_ratio, 2),
                "RVol": round(e.rvol_ratio, 2) if e.rvol_ratio is not None else None,
                "Confluence": conf_map.get(e.symbol, "-"),
            }
        )
    return pd.DataFrame(rows)


def backtest_summary_to_dataframe(bt_data: Dict[str, Any]) -> pd.DataFrame:
    """Flatten structured backtest summary dict into a display DataFrame."""
    rows: List[Dict[str, Any]] = []
    for tf, info in (bt_data or {}).get("timeframes", {}).items():
        if info.get("symbols", 0) == 0:
            continue
        for variant, payload in info.get("variants", {}).items():
            s = payload.get("signal", {})
            b = payload.get("baseline", {})
            count = int(s.get("count", 0))
            if count == 0:
                rows.append(
                    {
                        "Timeframe": tf,
                        "Rule Variant": variant,
                        "Symbols": info["symbols"],
                        "Signals": 0,
                        "Hit +1b%": None,
                        "Avg +1b%": None,
                        "Hit +5b%": None,
                        "Avg +5b%": None,
                        "Base +5b%": None,
                        "Hit +10b%": None,
                        "Avg +10b%": None,
                        "Base +10b%": None,
                        "Avg MaxDD10%": None,
                    }
                )
            else:
                rows.append(
                    {
                        "Timeframe": tf,
                        "Rule Variant": variant,
                        "Symbols": info["symbols"],
                        "Signals": count,
                        "Hit +1b%": round(s.get("hit_1", 0.0), 1),
                        "Avg +1b%": round(s.get("avg_1", 0.0), 2),
                        "Hit +5b%": round(s.get("hit_5", 0.0), 1),
                        "Avg +5b%": round(s.get("avg_5", 0.0), 2),
                        "Base +5b%": round(b.get("avg_5", 0.0), 2),
                        "Hit +10b%": round(s.get("hit_10", 0.0), 1),
                        "Avg +10b%": round(s.get("avg_10", 0.0), 2),
                        "Base +10b%": round(b.get("avg_10", 0.0), 2),
                        "Avg MaxDD10%": round(s.get("avg_mdd_10", 0.0), 2),
                    }
                )
    return pd.DataFrame(rows)


def compute_pivot_levels(
    df: pd.DataFrame,
    timeframe: str,
    pivot_mode: str = "Auto",
) -> Optional[Dict[str, Any]]:
    """Compute Standard Floor Pivot Points (P, R1, R2, S1, S2) from the last completed period."""
    if df is None or df.empty or pivot_mode == "Off":
        return None

    mode = pivot_mode
    if mode == "Auto":
        mode = "Daily" if timeframe in ("15m", "1h") else "Monthly"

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

    prev_key = unique_keys[-2]
    cur_key = unique_keys[-1]
    prev_slice = df[keys == prev_key]
    cur_count = int((keys == cur_key).sum())
    if prev_slice.empty:
        return None

    h = float(prev_slice["high"].max())
    l = float(prev_slice["low"].min())
    c = float(prev_slice["close"].iloc[-1])
    p = (h + l + c) / 3.0
    r1 = 2.0 * p - l
    s1 = 2.0 * p - h
    r2 = p + (h - l)
    s2 = p - (h - l)
    return {
        "mode": mode,
        "cur_bars": max(cur_count, 1),
        "P": round(p, 2),
        "R1": round(r1, 2),
        "R2": round(r2, 2),
        "S1": round(s1, 2),
        "S2": round(s2, 2),
    }


def build_chart_figure(
    df: pd.DataFrame,
    symbol: str,
    timeframe: str,
    cfg: Dict[str, Any],
    ev: Optional[RuleEval] = None,
    bars_to_show: int = 120,
    pivot_mode: str = "Auto",
) -> go.Figure:
    """Build a Plotly candlestick + EMA + coil box + breakout level + volume chart."""
    df_ind = compute_indicators(df, cfg)
    view = df_ind.tail(bars_to_show).copy()
    x_labels = [ts.strftime("%Y-%m-%d %H:%M") if timeframe not in ("1d", "1w") else ts.strftime("%Y-%m-%d") for ts in view.index]

    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.05,
        row_heights=[0.76, 0.24],
    )

    fig.add_trace(
        go.Candlestick(
            x=x_labels,
            open=view["open"],
            high=view["high"],
            low=view["low"],
            close=view["close"],
            name=symbol,
            increasing_line_color="#16a34a",
            decreasing_line_color="#dc2626",
        ),
        row=1,
        col=1,
    )

    ema_styles = [
        ("ema9", "EMA 9", "#2563eb", 1.5),
        ("ema21", "EMA 21", "#f59e0b", 1.7),
        ("ema50", "EMA 50", "#8b5cf6", 1.8),
        ("ema200", "EMA 200", "#64748b", 2.0),
    ]
    for col, label, color, width in ema_styles:
        fig.add_trace(
            go.Scatter(
                x=x_labels,
                y=view[col],
                mode="lines",
                name=label,
                line={"color": color, "width": width},
            ),
            row=1,
            col=1,
        )

    tf_cfg = cfg["timeframes"][timeframe]
    coil_k = int(tf_cfg["coil_bars"])
    if len(view) > coil_k + 1:
        coil_slice = view.iloc[-1 - coil_k : -1]
        coil_x0 = x_labels[-1 - coil_k]
        coil_x1 = x_labels[-2]
        coil_hi = float(coil_slice["high"].max())
        coil_lo = float(coil_slice["low"].min())
        fig.add_shape(
            type="rect",
            x0=coil_x0,
            x1=coil_x1,
            y0=coil_lo,
            y1=coil_hi,
            fillcolor="rgba(59, 130, 246, 0.14)",
            line={"color": "#3b82f6", "width": 1.2, "dash": "dot"},
            row=1,
            col=1,
        )

    if ev is not None:
        fig.add_hline(
            y=ev.breakout_level,
            line_dash="dash",
            line_color="#10b981",
            annotation_text=f"Breakout ({ev.setup_type}) {ev.breakout_level:.2f}",
            annotation_position="top left",
            row=1,
            col=1,
        )
        if ev.wedge_coords:
            wc = ev.wedge_coords
            fmt = "%Y-%m-%d %H:%M" if timeframe not in ("1d", "1w") else "%Y-%m-%d"
            wx0 = wc["x_start"].strftime(fmt)
            wx1 = wc["x_end"].strftime(fmt)
            if wx0 in x_labels and wx1 in x_labels:
                fig.add_trace(
                    go.Scatter(
                        x=[wx0, wx1],
                        y=[wc["upper_y0"], wc["upper_y1"]],
                        mode="lines",
                        name="Wedge Upper",
                        line={"color": "#22d3ee", "width": 2.0, "dash": "solid"},
                    ),
                    row=1,
                    col=1,
                )
                fig.add_trace(
                    go.Scatter(
                        x=[wx0, wx1],
                        y=[wc["lower_y0"], wc["lower_y1"]],
                        mode="lines",
                        name="Wedge Support",
                        line={"color": "#22d3ee", "width": 1.6, "dash": "dot"},
                    ),
                    row=1,
                    col=1,
                )

    pivots = compute_pivot_levels(df, timeframe, pivot_mode=pivot_mode)
    if pivots is not None:
        span_n = min(len(x_labels), max(15, pivots["cur_bars"]))
        px = x_labels[-span_n:]
        for lvl_name, p_color, p_dash in [
            ("R2", "rgba(248, 113, 113, 0.75)", "dot"),
            ("R1", "rgba(239, 68, 68, 0.9)", "dash"),
            ("P", "rgba(234, 179, 8, 0.95)", "dash"),
            ("S1", "rgba(34, 197, 94, 0.9)", "dash"),
            ("S2", "rgba(74, 222, 128, 0.75)", "dot"),
        ]:
            fig.add_trace(
                go.Scatter(
                    x=px,
                    y=[pivots[lvl_name]] * len(px),
                    mode="lines",
                    name=f"{lvl_name} {pivots[lvl_name]:.2f}",
                    line={"color": p_color, "width": 1.2, "dash": p_dash},
                ),
                row=1,
                col=1,
            )

    bar_colors = [
        "rgba(22, 163, 74, 0.7)" if c >= o else "rgba(220, 38, 38, 0.7)"
        for o, c in zip(view["open"], view["close"])
    ]
    fig.add_trace(
        go.Bar(
            x=x_labels,
            y=view["volume"],
            name="Volume",
            marker_color=bar_colors,
            showlegend=False,
        ),
        row=2,
        col=1,
    )
    if "vol_avg20" in view.columns:
        fig.add_trace(
            go.Scatter(
                x=x_labels,
                y=view["vol_avg20"],
                mode="lines",
                name="Vol Avg20",
                line={"color": "#f59e0b", "width": 1.2},
            ),
            row=2,
            col=1,
        )

    fig.update_layout(
        title=f"{symbol} [{timeframe}] — Tight-Coil Breakout View",
        xaxis_rangeslider_visible=False,
        height=620,
        margin={"l": 20, "r": 20, "t": 45, "b": 20},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.01, "xanchor": "right", "x": 1},
        template="plotly_dark",
    )
    fig.update_xaxes(type="category", nticks=10)
    return fig


def _to_tv_time(ts: pd.Timestamp, timeframe: str) -> Any:
    """Format timestamp for TradingView Lightweight Charts (date string for 1d/1w, ET wall-clock epoch for intraday)."""
    if timeframe in ("1d", "1w"):
        return ts.strftime("%Y-%m-%d")
    # Lightweight Charts renders epochs as UTC; encode US/Eastern wall-clock (DST-aware) so the axis shows ET times.
    local = ts.tz_convert(ET).tz_localize(None) if ts.tzinfo is not None else ts
    return int(local.to_pydatetime().replace(tzinfo=dt.timezone.utc).timestamp())


def build_lightweight_chart_payload(
    df: pd.DataFrame,
    symbol: str,
    timeframe: str,
    cfg: Dict[str, Any],
    ev: Optional[RuleEval] = None,
    bars_to_show: int = 120,
    pivot_mode: str = "Auto",
) -> List[Dict[str, Any]]:
    """Build multipane TradingView Lightweight Charts config + series payload."""
    df_ind = compute_indicators(df, cfg)
    view = df_ind.tail(bars_to_show).copy()
    times = [_to_tv_time(ts, timeframe) for ts in view.index]

    candle_data = [
        {
            "time": t,
            "open": round(float(o), 2),
            "high": round(float(h), 2),
            "low": round(float(l), 2),
            "close": round(float(c), 2),
        }
        for t, o, h, l, c in zip(times, view["open"], view["high"], view["low"], view["close"])
    ]

    price_series: List[Dict[str, Any]] = [
        {
            "type": "Candlestick",
            "data": candle_data,
            "options": {
                "upColor": "#16a34a",
                "downColor": "#dc2626",
                "borderVisible": False,
                "wickUpColor": "#16a34a",
                "wickDownColor": "#dc2626",
            },
        }
    ]

    for col, title, color, width in [
        ("ema9", "EMA 9", "#22c55e", 1),
        ("ema21", "EMA 21", "#f59e0b", 2),
        ("ema50", "EMA 50", "#3b82f6", 2),
        ("ema200", "EMA 200", "#a855f7", 2),
    ]:
        line_data = [
            {"time": t, "value": round(float(v), 2)}
            for t, v in zip(times, view[col])
            if pd.notna(v)
        ]
        price_series.append(
            {
                "type": "Line",
                "data": line_data,
                "options": {
                    "color": color,
                    "lineWidth": width,
                    "priceLineVisible": False,
                    "lastValueVisible": True,
                    "title": title,
                },
            }
        )

    tf_cfg = cfg["timeframes"][timeframe]
    coil_k = int(tf_cfg["coil_bars"])
    if len(view) > coil_k + 1:
        coil_slice = view.iloc[-1 - coil_k : -1]
        coil_times = times[-1 - coil_k : -1]
        coil_hi = round(float(coil_slice["high"].max()), 2)
        coil_lo = round(float(coil_slice["low"].min()), 2)
        for label, lvl in [("Coil High", coil_hi), ("Coil Low", coil_lo)]:
            price_series.append(
                {
                    "type": "Line",
                    "data": [{"time": t, "value": lvl} for t in coil_times],
                    "options": {
                        "color": "rgba(96, 165, 250, 0.9)",
                        "lineWidth": 1,
                        "lineStyle": 2,
                        "priceLineVisible": False,
                        "lastValueVisible": False,
                        "title": label,
                    },
                }
            )

    if ev is not None:
        bo_lvl = round(float(ev.breakout_level), 2)
        price_series.append(
            {
                "type": "Line",
                "data": [{"time": t, "value": bo_lvl} for t in times[max(0, len(times) - 40) :]],
                "options": {
                    "color": "#10b981",
                    "lineWidth": 1,
                    "lineStyle": 2,
                    "priceLineVisible": False,
                    "lastValueVisible": True,
                    "title": f"Trigger ({ev.setup_type})",
                },
            }
        )
        if ev.wedge_coords:
            wc = ev.wedge_coords
            ts_list = list(view.index)
            try:
                i0 = ts_list.index(wc["x_start"])
                i1 = ts_list.index(wc["x_end"])
                if i1 > i0:
                    span = i1 - i0
                    upper_pts = [
                        {
                            "time": times[j],
                            "value": round(wc["upper_y0"] + (wc["upper_y1"] - wc["upper_y0"]) * ((j - i0) / span), 2),
                        }
                        for j in range(i0, i1 + 1)
                    ]
                    lower_pts = [
                        {
                            "time": times[j],
                            "value": round(wc["lower_y0"] + (wc["lower_y1"] - wc["lower_y0"]) * ((j - i0) / span), 2),
                        }
                        for j in range(i0, i1 + 1)
                    ]
                    price_series.append(
                        {
                            "type": "Line",
                            "data": upper_pts,
                            "options": {
                                "color": "#22d3ee",
                                "lineWidth": 2,
                                "priceLineVisible": False,
                                "lastValueVisible": False,
                                "title": "Wedge Upper",
                            },
                        }
                    )
                    price_series.append(
                        {
                            "type": "Line",
                            "data": lower_pts,
                            "options": {
                                "color": "#22d3ee",
                                "lineWidth": 1,
                                "lineStyle": 1,
                                "priceLineVisible": False,
                                "lastValueVisible": False,
                                "title": "Wedge Support",
                            },
                        }
                    )
            except ValueError:
                pass

    pivots = compute_pivot_levels(df, timeframe, pivot_mode=pivot_mode)
    if pivots is not None:
        span_n = min(len(times), max(15, pivots["cur_bars"]))
        p_times = times[-span_n:]
        for lvl_name, p_color, p_style in [
            ("R2", "rgba(248, 113, 113, 0.75)", 3),
            ("R1", "rgba(239, 68, 68, 0.9)", 2),
            ("P", "rgba(234, 179, 8, 0.95)", 2),
            ("S1", "rgba(34, 197, 94, 0.9)", 2),
            ("S2", "rgba(74, 222, 128, 0.75)", 3),
        ]:
            price_series.append(
                {
                    "type": "Line",
                    "data": [{"time": t, "value": pivots[lvl_name]} for t in p_times],
                    "options": {
                        "color": p_color,
                        "lineWidth": 1,
                        "lineStyle": p_style,
                        "priceLineVisible": False,
                        "lastValueVisible": True,
                        "title": lvl_name,
                    },
                }
            )

    vol_data = [
        {
            "time": t,
            "value": float(v),
            "color": "rgba(22, 163, 74, 0.7)" if c >= o else "rgba(220, 38, 38, 0.7)",
        }
        for t, o, c, v in zip(times, view["open"], view["close"], view["volume"])
    ]
    vol_series: List[Dict[str, Any]] = [
        {
            "type": "Histogram",
            "data": vol_data,
            "options": {"priceFormat": {"type": "volume"}, "priceLineVisible": False},
        }
    ]
    if "vol_avg20" in view.columns:
        vol_avg_data = [
            {"time": t, "value": float(v)}
            for t, v in zip(times, view["vol_avg20"])
            if pd.notna(v)
        ]
        vol_series.append(
            {
                "type": "Line",
                "data": vol_avg_data,
                "options": {
                    "color": "#f59e0b",
                    "lineWidth": 1,
                    "priceLineVisible": False,
                    "lastValueVisible": False,
                },
            }
        )

    is_intraday = timeframe not in ("1d", "1w")
    base_chart_opts = {
        "layout": {
            "background": {"type": "solid", "color": "#0e1117"},
            "textColor": "#d1d5db",
        },
        "grid": {
            "vertLines": {"color": "rgba(55, 65, 81, 0.35)"},
            "horzLines": {"color": "rgba(55, 65, 81, 0.35)"},
        },
        "crosshair": {"mode": 0},
        "rightPriceScale": {"borderColor": "rgba(75, 85, 99, 0.6)"},
        "timeScale": {
            "borderColor": "rgba(75, 85, 99, 0.6)",
            "timeVisible": is_intraday,
            "secondsVisible": False,
            "rightOffset": 5,
        },
    }

    main_opts = copy.deepcopy(base_chart_opts)
    main_opts["height"] = 450
    main_opts["watermark"] = {
        "visible": True,
        "fontSize": 32,
        "horzAlign": "center",
        "vertAlign": "center",
        "color": "rgba(148, 163, 184, 0.14)",
        "text": f"{symbol} • {timeframe}",
    }

    vol_opts = copy.deepcopy(base_chart_opts)
    vol_opts["height"] = 135
    vol_opts["timeScale"]["visible"] = True

    return [
        {"chart": main_opts, "series": price_series},
        {"chart": vol_opts, "series": vol_series},
    ]


def render_screenshot_controls() -> None:
    """Render full-page PNG screenshot (via html2canvas) and Print/PDF buttons."""
    html_code = """
    <style>
      .cap-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; font-family: sans-serif; }
      .cap-btn {
        background: #1f2937; color: #f9fafb; border: 1px solid #374151;
        border-radius: 6px; padding: 6px 12px; font-size: 13px; cursor: pointer;
      }
      .cap-btn:hover { background: #374151; }
      .cap-status { font-size: 12px; color: #9ca3af; }
    </style>
    <div class="cap-row">
      <button class="cap-btn" id="btnPng" onclick="captureFullPage()">📸 Full-Page Screenshot (.png)</button>
      <button class="cap-btn" onclick="printFullPage()">🖨️ Print / Save PDF</button>
      <span class="cap-status" id="capStatus"></span>
    </div>
    <script src="https://cdn.jsdelivr.net/npm/html2canvas@1.4.1/dist/html2canvas.min.js"
            integrity="sha384-ZZ1pncU3bQe8y31yfZdMFdSpttDoPmOZg2wguVK9almUodir1PghgT0eY7Mrty8H"
            crossorigin="anonymous"></script>
    <script>
      function printFullPage() {
        const pdoc = window.parent.document;
        let styleEl = pdoc.getElementById('tight-coil-print-css');
        if (!styleEl) {
          styleEl = pdoc.createElement('style');
          styleEl.id = 'tight-coil-print-css';
          styleEl.textContent = '@media print { [data-testid="stAppViewContainer"], [data-testid="stMain"], section.main { overflow: visible !important; height: auto !important; max-height: none !important; } }';
          pdoc.head.appendChild(styleEl);
        }
        window.parent.print();
      }

      async function captureFullPage() {
        const status = document.getElementById('capStatus');
        const btn = document.getElementById('btnPng');
        if (typeof html2canvas === 'undefined') {
          status.textContent = 'html2canvas unavailable offline — use Print / Save PDF.';
          return;
        }
        btn.disabled = true;
        status.textContent = 'Capturing full page...';

        const pdoc = window.parent.document;
        const appView = pdoc.querySelector('[data-testid="stAppViewContainer"]') || pdoc.body;
        const mainSec = pdoc.querySelector('[data-testid="stMain"]') || pdoc.querySelector('section.main') || appView;

        // Snapshot same-origin chart iframes (e.g. TradingView Lightweight Charts) into temporary <img> overlays
        const snapshots = [];
        const iframes = mainSec.querySelectorAll('iframe');
        for (const ifr of iframes) {
          try {
            if (ifr === window.frameElement) continue;
            const idoc = ifr.contentDocument;
            if (!idoc) continue;
            const canvases = idoc.querySelectorAll('canvas');
            if (!canvases.length) continue;
            const rect = ifr.getBoundingClientRect();
            const merged = pdoc.createElement('canvas');
            merged.width = Math.max(1, Math.round(rect.width));
            merged.height = Math.max(1, Math.round(rect.height));
            const ctx = merged.getContext('2d');
            for (const c of canvases) {
              const cr = c.getBoundingClientRect();
              ctx.drawImage(c, cr.left, cr.top, cr.width, cr.height);
            }
            const img = pdoc.createElement('img');
            img.src = merged.toDataURL('image/png');
            img.style.width = rect.width + 'px';
            img.style.height = rect.height + 'px';
            img.style.display = 'block';
            const prevDisplay = ifr.style.display;
            ifr.parentNode.insertBefore(img, ifr);
            ifr.style.display = 'none';
            snapshots.push({ ifr, img, prevDisplay });
          } catch (e) { /* skip cross-origin iframes */ }
        }

        // Expand scrollable containers so html2canvas captures entire page height
        const containers = [pdoc.documentElement, pdoc.body, appView, mainSec].filter(Boolean);
        const savedStyles = containers.map(el => ({
          el,
          overflow: el.style.overflow,
          overflowY: el.style.overflowY,
          height: el.style.height,
          maxHeight: el.style.maxHeight
        }));
        for (const el of containers) {
          el.style.overflow = 'visible';
          el.style.overflowY = 'visible';
          el.style.height = 'auto';
          el.style.maxHeight = 'none';
        }

        try {
          await new Promise(r => setTimeout(r, 150));
          const fullW = Math.max(mainSec.scrollWidth, appView.scrollWidth);
          const fullH = Math.max(mainSec.scrollHeight, appView.scrollHeight);
          const canvas = await html2canvas(appView, {
            useCORS: true,
            allowTaint: true,
            backgroundColor: '#0e1117',
            scale: 1.5,
            width: fullW,
            height: fullH,
            windowWidth: fullW,
            windowHeight: fullH,
            scrollX: 0,
            scrollY: 0
          });
          const ts = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
          const link = pdoc.createElement('a');
          link.download = `tight_coil_screener_${ts}.png`;
          link.href = canvas.toDataURL('image/png');
          pdoc.body.appendChild(link);
          link.click();
          pdoc.body.removeChild(link);
          status.textContent = `Saved (${fullW}x${fullH}px)`;
        } catch (err) {
          status.textContent = 'Capture error: ' + (err && err.message ? err.message : err);
        } finally {
          for (const s of savedStyles) {
            s.el.style.overflow = s.overflow;
            s.el.style.overflowY = s.overflowY;
            s.el.style.height = s.height;
            s.el.style.maxHeight = s.maxHeight;
          }
          for (const sn of snapshots) {
            sn.ifr.style.display = sn.prevDisplay;
            if (sn.img.parentNode) sn.img.parentNode.removeChild(sn.img);
          }
          btn.disabled = false;
        }
      }
    </script>
    """
    components.html(html_code, height=46)


def _build_runtime_config(
    breakout_mode: str,
    contraction_metric: str,
    contraction_ratio_max: float,
    strong_close_min: float,
    require_coil_1d: bool,
    require_fresh_breakout: bool,
    coil_15m_pct: float,
    coil_1h_pct: float,
    ext_1d_pct: float,
) -> Dict[str, Any]:
    cfg = copy.deepcopy(CONFIG)
    cfg["breakout_mode"] = breakout_mode
    cfg["contraction_metric"] = contraction_metric
    cfg["contraction_ratio_max"] = contraction_ratio_max
    cfg["strong_close_min"] = strong_close_min
    cfg["require_fresh_breakout"] = require_fresh_breakout
    cfg["timeframes"]["1d"]["require_coil"] = require_coil_1d
    cfg["timeframes"]["15m"]["coil_max_range_pct"] = coil_15m_pct
    cfg["timeframes"]["1h"]["coil_max_range_pct"] = coil_1h_pct
    cfg["timeframes"]["1d"]["max_ext_ema21_pct"] = ext_1d_pct
    return cfg


def config_differs(scan_cfg: Optional[Dict[str, Any]], current_cfg: Dict[str, Any]) -> bool:
    """Return True if sidebar rule thresholds changed since the last scan was executed."""
    if not scan_cfg:
        return False
    return scan_cfg != current_cfg


@st.cache_resource(show_spinner=False)
def _get_cached_provider(provider_name: str, cache_dir: str, cache_format: str) -> MarketDataProvider:
    """Reuse a single cached MarketDataProvider instance across Streamlit reruns."""
    cfg_copy = copy.deepcopy(CONFIG)
    cfg_copy["cache_dir"] = cache_dir
    cfg_copy["cache_format"] = cache_format
    provider = build_provider(provider_name, cfg=cfg_copy)
    return provider


def _render_symbol_chart_panel(
    chosen_sym: str,
    chosen_tf: str,
    state: Dict[str, Any],
    runtime_cfg: Dict[str, Any],
    results_by_tf: Dict[str, List[RuleEval]],
    asof_dt: Optional[dt.datetime],
    closed_only: bool,
    bars_to_show: int,
    chart_engine: str,
    pivot_mode: str,
    key_prefix: str = "main",
) -> None:
    """Render TradingView Lightweight / Plotly chart, Pivot levels, and Rule Checklist."""
    scan_cfg = state.get("runtime_cfg")
    is_stale = config_differs(scan_cfg, runtime_cfg)
    chart_cfg = scan_cfg or runtime_cfg
    try:
        chart_provider = _get_cached_provider(
            state["provider_name"],
            str(chart_cfg["cache_dir"]),
            str(chart_cfg.get("cache_format", "parquet")),
        )
        chart_provider.prepare([chosen_sym], refresh_cache=False)
        df_chart = chart_provider.fetch_ohlcv(
            chosen_sym,
            chosen_tf,
            lookback_days=int(chart_cfg["lookback_days"][chosen_tf]),
            refresh_cache=False,
            asof=asof_dt,
        )
        if asof_dt is not None and chosen_tf == "1d":
            mh = chart_cfg["market_hours"]
            asof_min = asof_dt.hour * 60 + asof_dt.minute
            if mh["open_hour"] * 60 + mh["open_minute"] <= asof_min < mh["close_hour"] * 60 + mh["close_minute"]:
                intra = chart_provider.fetch_ohlcv(
                    chosen_sym,
                    "15m",
                    lookback_days=int(chart_cfg["lookback_days"]["15m"]),
                    refresh_cache=False,
                    asof=asof_dt,
                )
                df_chart = reconstruct_daily_asof(df_chart, intra, asof_dt)
        if closed_only:
            df_chart = drop_open_bar(df_chart, chosen_tf, now=asof_dt or now_et(), cfg=chart_cfg)

        match_ev = next(
            (e for e in results_by_tf.get(chosen_tf, []) if e.symbol == chosen_sym),
            None,
        )
        pivots = compute_pivot_levels(df_chart, chosen_tf, pivot_mode=pivot_mode)
        left_col, right_col = st.columns([3, 1.3])
        with left_col:
            if chart_engine == "TradingView Lightweight":
                st.markdown(f"**{chosen_sym} [{chosen_tf}] — TradingView Lightweight Chart**")
                tv_charts = build_lightweight_chart_payload(
                    df_chart,
                    symbol=chosen_sym,
                    timeframe=chosen_tf,
                    cfg=chart_cfg,
                    ev=match_ev,
                    bars_to_show=bars_to_show,
                    pivot_mode=pivot_mode,
                )
                renderLightweightCharts(
                    tv_charts,
                    key=f"{key_prefix}_tv_{chosen_sym}_{chosen_tf}_{bars_to_show}_{pivot_mode}",
                )
            else:
                fig = build_chart_figure(
                    df_chart,
                    symbol=chosen_sym,
                    timeframe=chosen_tf,
                    cfg=chart_cfg,
                    ev=match_ev,
                    bars_to_show=bars_to_show,
                    pivot_mode=pivot_mode,
                )
                st.plotly_chart(fig, width="stretch", key=f"{key_prefix}_plotly_{chosen_sym}_{chosen_tf}_{bars_to_show}_{pivot_mode}")
            if pivots is not None:
                st.caption(
                    f"Pivot ({pivots['mode']}): "
                    f"S2={pivots['S2']:.2f} | S1={pivots['S1']:.2f} | "
                    f"**P={pivots['P']:.2f}** | R1={pivots['R1']:.2f} | R2={pivots['R2']:.2f}"
                )
        with right_col:
            st.subheader("Rule Checklist")
            if match_ev is None:
                st.info("No evaluation available (insufficient or skipped bars).")
            else:
                if is_stale:
                    st.warning("Sidebar rules changed since the last scan. Click 'Run Scan Now' to re-evaluate.")
                    st.markdown("**Status:** `STALE (re-run scan)`")
                else:
                    status_badge = "PASS" if match_ev.passed_required else f"FAIL ({len(match_ev.failed_rules)})"
                    bar_state = "Forming" if match_ev.is_forming else "Confirmed"
                    st.markdown(f"**Status:** `{status_badge}` ({bar_state}) | **Score:** `{match_ev.quality_score}/3`")
                for rule_name, detail in match_ev.rule_details.items():
                    icon = "✅" if detail.startswith("PASS") else "❌"
                    st.markdown(f"{icon} **{rule_name}**: `{detail}`")
    except Exception as exc:
        st.error(f"Could not load chart for {chosen_sym} [{chosen_tf}]: {exc}")


def _handle_table_selection(df: pd.DataFrame, event: Any, tf: str, table_key: str) -> None:
    """Detect row click in st.dataframe and open that symbol's chart."""
    sel_rows = list(getattr(getattr(event, "selection", None), "rows", []) or [])
    prev_key = f"_prev_{table_key}"
    prev_rows = st.session_state.get(prev_key, [])
    if sel_rows != prev_rows:
        st.session_state[prev_key] = sel_rows
        if sel_rows and sel_rows[0] < len(df):
            sym = str(df.iloc[sel_rows[0]]["Symbol"])
            st.session_state["inline_chart_target"] = (sym, tf)
            st.session_state["inspector_sym"] = sym
            st.session_state["inspector_tf"] = tf


def main() -> None:
    st.set_page_config(
        page_title="US Tight-Coil Breakout Screener",
        page_icon="📈",
        layout="wide",
    )

    st.title("US Tight-Coil Momentum-Breakout Screener")
    render_screenshot_controls()

    with st.sidebar:
        st.header("Scanner Settings")
        provider_name = st.selectbox("Market Data Provider", ["yfinance", "alpaca"], index=0)
        if provider_name == "alpaca":
            creds_ok = bool(
                (os.environ.get("ALPACA_API_KEY_ID") or os.environ.get("APCA_API_KEY_ID") or "").strip()
                and (os.environ.get("ALPACA_API_SECRET_KEY") or os.environ.get("APCA_API_SECRET_KEY") or "").strip()
            )
            if creds_ok:
                feed = os.environ.get("ALPACA_FEED", "sip").lower()
                delayed = feed == "sip" and os.environ.get("ALPACA_REALTIME", "") not in ("1", "true", "yes")
                st.success(f"Alpaca keys detected · feed={feed}{' (15-min delayed)' if delayed else ''}")
            else:
                st.warning("Set ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY (free keys at app.alpaca.markets)")

        universe_mode = st.radio("Symbol Universe", UNIVERSE_OPTIONS, index=0)
        custom_text = ""
        if universe_mode == "Custom List":
            custom_text = st.text_area(
                "Symbols (one per line or comma-separated)",
                value="NVDA\nAAPL\nMSFT\nAMZN\nMETA",
                height=120,
            )
        elif universe_mode in _UNIVERSE_SOURCES:
            cfg_key, fetcher = _UNIVERSE_SOURCES[universe_mode]
            uni_file = Path(CONFIG[cfg_key])
            if st.button(f"Refresh {universe_mode} List"):
                with st.spinner(f"Downloading {universe_mode} constituents..."):
                    try:
                        syms = fetcher(output_path=uni_file)
                        st.success(f"Refreshed {len(syms)} {universe_mode} symbols")
                    except Exception as exc:
                        st.error(f"{universe_mode} refresh failed: {exc}")

        liquidity_on = st.checkbox(
            "Liquidity gate (price ≥ $%.0f, avg $vol ≥ $%.0fM)"
            % (CONFIG["liquidity"]["min_price"], CONFIG["liquidity"]["min_avg_dollar_volume"] / 1e6),
            value=bool(CONFIG["liquidity"]["enabled"]),
        )

        timeframes = st.multiselect("Timeframes", ["1h", "1d", "1w"], default=["1h", "1d", "1w"])
        closed_only = st.checkbox("Closed bars only (--closed-only)", value=False)
        require_volume = st.checkbox("Require Volume > 1.5x (--volume)", value=False)
        show_near = st.checkbox("Show near-misses (failed 1 rule)", value=True)
        refresh_cache = st.checkbox("Force refresh cache", value=False)

        use_asof = st.checkbox("Replay past ET time (--asof)", value=False)
        asof_dt: Optional[dt.datetime] = None
        if use_asof:
            asof_d = st.date_input("Date (ET)", value=now_et().date() - dt.timedelta(days=7))
            asof_t = st.time_input("Time (ET)", value=dt.time(13, 30))
            asof_dt = dt.datetime.combine(asof_d, asof_t, tzinfo=ET)

        with st.expander("Tune Rule Thresholds"):
            breakout_mode = st.selectbox(
                "Breakout setup mode",
                ["both", "wedge", "horizontal"],
                index=0,
                help="both = Horizontal OR Converging Wedge/Flag; wedge = MOTILALOFS-style tightening triangle only",
            )
            contraction_metric = st.selectbox(
                "Contraction metric",
                ["atr", "range"],
                index=0 if CONFIG["contraction_metric"] == "atr" else 1,
            )
            contraction_ratio_max = st.slider(
                "Max contraction ratio",
                min_value=0.40,
                max_value=1.10,
                value=float(CONFIG["contraction_ratio_max"]),
                step=0.05,
            )
            strong_close_min = st.slider(
                "Min strong close ratio",
                min_value=0.40,
                max_value=0.90,
                value=float(CONFIG["strong_close_min"]),
                step=0.05,
            )
            coil_15m_pct = float(CONFIG["timeframes"]["15m"]["coil_max_range_pct"])
            coil_1h_pct = st.slider(
                "1h max coil width %",
                min_value=1.0,
                max_value=5.0,
                value=float(CONFIG["timeframes"]["1h"]["coil_max_range_pct"]),
                step=0.2,
            )
            ext_1d_pct = st.slider(
                "1d max % above EMA21",
                min_value=5.0,
                max_value=20.0,
                value=float(CONFIG["timeframes"]["1d"]["max_ext_ema21_pct"]),
                step=0.5,
            )
            require_coil_1d = st.checkbox(
                "Require coil rules on 1d",
                value=bool(CONFIG["timeframes"]["1d"]["require_coil"]),
            )
            require_fresh_breakout = st.checkbox(
                "Fresh breakout only (exclude multi-day runs)",
                value=bool(CONFIG.get("require_fresh_breakout", True)),
            )

        auto_refresh = st.checkbox("Auto-refresh during market hours", value=False)
        refresh_sec = st.slider("Refresh interval (sec)", 60, 300, int(CONFIG["default_scan_interval_sec"]), step=30)
        run_clicked = st.button("Run Scan Now", type="primary", width="stretch")

    if not timeframes:
        st.warning("Select at least one timeframe in the sidebar.")
        return

    runtime_cfg = _build_runtime_config(
        breakout_mode=breakout_mode,
        contraction_metric=contraction_metric,
        contraction_ratio_max=contraction_ratio_max,
        strong_close_min=strong_close_min,
        require_coil_1d=require_coil_1d,
        require_fresh_breakout=require_fresh_breakout,
        coil_15m_pct=coil_15m_pct,
        coil_1h_pct=coil_1h_pct,
        ext_1d_pct=ext_1d_pct,
    )
    runtime_cfg["liquidity"] = dict(runtime_cfg.get("liquidity", CONFIG["liquidity"]), enabled=bool(liquidity_on))

    universe_warnings: List[str] = []
    symbols = resolve_universe(universe_mode, custom_text=custom_text, warnings_out=universe_warnings)
    for w_msg in universe_warnings:
        st.warning(w_msg)
    if not symbols:
        st.warning("Symbol list is empty.")
        return

    if "prev_passing" not in st.session_state:
        st.session_state["prev_passing"] = None
    if "recorded_keys" not in st.session_state:
        st.session_state["recorded_keys"] = set()
    if "scan_state" not in st.session_state:
        st.session_state["scan_state"] = None

    should_run = run_clicked or st.session_state["scan_state"] is None
    if auto_refresh and not use_asof and is_market_open():
        last_ts = (st.session_state["scan_state"] or {}).get("epoch", 0.0)
        if time.time() - last_ts >= refresh_sec:
            should_run = True

    if should_run:
        progress_bar = st.progress(0, text=f"Scanning 0/{len(symbols)} (0%) via {provider_name}...")
        t0 = time.perf_counter()
        try:
            provider = _get_cached_provider(
                provider_name,
                str(runtime_cfg["cache_dir"]),
                str(runtime_cfg.get("cache_format", "parquet")),
            )
            valid_symbols, unmapped = provider.prepare(symbols, refresh_cache=refresh_cache)

            def _on_scan_progress(done: int, total: int, sym: str) -> None:
                pct = min(100, int(done * 100 / max(total, 1)))
                progress_bar.progress(
                    min(1.0, done / max(total, 1)),
                    text=f"Scanning {done}/{total} ({pct}%) — {sym}",
                )

            results_by_tf, no_data, skipped_short, invalid_syms, _ = run_scan_once(
                provider,
                symbols=valid_symbols,
                timeframes=timeframes,
                cfg=runtime_cfg,
                refresh_cache=refresh_cache,
                closed_only=closed_only,
                volume_mode=require_volume,
                asof=asof_dt,
                prev_passing=st.session_state["prev_passing"],
                progress_callback=_on_scan_progress,
            )
            elapsed = time.perf_counter() - t0
            progress_bar.empty()

            all_evals: List[RuleEval] = []
            passing_evals: List[RuleEval] = []
            cur_passing = set()
            for tf in timeframes:
                for ev in results_by_tf.get(tf, []):
                    all_evals.append(ev)
                    if ev.passed_required:
                        cur_passing.add((tf, ev.symbol))
                        passing_evals.append(ev)
            if not use_asof:
                append_signals_log(
                    Path(runtime_cfg["signals_log_csv"]),
                    passing_evals,
                    recorded_keys=st.session_state["recorded_keys"],
                    scan_ts=now_et(),
                    cfg=runtime_cfg,
                    all_evals=all_evals,
                )
                st.session_state["prev_passing"] = cur_passing

            st.session_state["scan_state"] = {
                "results_by_tf": results_by_tf,
                "no_data": no_data,
                "unmapped": unmapped,
                "skipped_short": skipped_short,
                "invalid_syms": invalid_syms,
                "elapsed": elapsed,
                "scan_time": asof_dt or now_et(),
                "epoch": time.time(),
                "valid_symbols": valid_symbols,
                "provider_name": provider_name,
                "timeframes": list(timeframes),
                "runtime_cfg": copy.deepcopy(runtime_cfg),
            }
        except Exception as exc:
            progress_bar.empty()
            st.error(f"Scan failed: {exc}")
            return

    state = st.session_state["scan_state"]
    if not state:
        return

    if config_differs(state.get("runtime_cfg"), runtime_cfg):
        st.warning("Sidebar rule settings changed since this scan ran. Click 'Run Scan Now' to update results and status badges.")

    results_by_tf: Dict[str, List[RuleEval]] = state["results_by_tf"]
    passing_by_sym: Dict[str, List[str]] = {}
    for tf in state["timeframes"]:
        for ev in results_by_tf.get(tf, []):
            if ev.passed_required:
                passing_by_sym.setdefault(ev.symbol, []).append(tf)

    n_tf = len(state["timeframes"])
    all_tf = sorted(s for s, tfs in passing_by_sym.items() if len(tfs) == n_tf and n_tf > 1)
    two_tf = sorted(f"{s} ({'+'.join(tfs)})" for s, tfs in passing_by_sym.items() if len(tfs) == 2 and n_tf > 2)
    one_tf = sorted(f"{s} ({'+'.join(tfs)})" for s, tfs in passing_by_sym.items() if len(tfs) == 1)

    mkt_open = is_market_open()
    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("Market (ET)", "OPEN" if mkt_open else "CLOSED")
    k2.metric("Symbols Scanned", len(state["valid_symbols"]))
    k3.metric("All-TF Confluence", len(all_tf))
    k4.metric("Total Signals", sum(len(tfs) for tfs in passing_by_sym.values()))
    k5.metric("Scan Duration", f"{state['elapsed']:.1f}s")

    st.caption(
        f"Provider: `{state['provider_name']}` | "
        f"Evaluated as of: `{state['scan_time'].strftime('%Y-%m-%d %H:%M:%S %Z')}` | "
        f"Mode: `{'Closed bars only' if closed_only else 'Live-forming bar'}`"
    )

    if all_tf or two_tf or one_tf:
        c1, c2, c3 = st.columns(3)
        c1.info(f"**All {n_tf} TFs:** {', '.join(all_tf) if all_tf else 'None'}")
        c2.info(f"**2 TFs:** {', '.join(two_tf) if two_tf else 'None'}")
        c3.info(f"**1 TF:** {', '.join(one_tf) if one_tf else 'None'}")

    tab_scan, tab_chart, tab_log = st.tabs(["Scanner Results", "Chart Inspector", "Signals Log & Backtest"])

    with tab_scan:
        st.caption("Click any row in Breakouts, Coiling Watchlist, or Near Misses to open its chart.")
        tf_tabs = st.tabs([f"{tf} ({sum(1 for e in results_by_tf.get(tf, []) if e.passed_required)})" for tf in state["timeframes"]])
        for tf_tab, tf in zip(tf_tabs, state["timeframes"]):
            with tf_tab:
                evals = results_by_tf.get(tf, [])
                conf_map = compute_confluence_map(results_by_tf, current_tf=tf)
                df_pass = evals_to_dataframe(evals, confluence_by_sym=conf_map)
                if df_pass.empty:
                    st.write(f"No stocks passed all required rules on `{tf}`.")
                else:
                    ev_pass = st.dataframe(
                        df_pass,
                        width="stretch",
                        hide_index=True,
                        key=f"tbl_pass_{tf}",
                        on_select="rerun",
                        selection_mode="single-row",
                    )
                    _handle_table_selection(df_pass, ev_pass, tf, f"tbl_pass_{tf}")

                df_watch = coiling_watchlist_to_dataframe(evals, confluence_by_sym=conf_map)
                st.subheader(f"Coiling Watchlist — Ready to Break Out ({len(df_watch)})")
                if df_watch.empty:
                    st.write(f"No stocks tightly coiling just below breakout on `{tf}`.")
                else:
                    ev_watch = st.dataframe(
                        df_watch,
                        width="stretch",
                        hide_index=True,
                        key=f"tbl_watch_{tf}",
                        on_select="rerun",
                        selection_mode="single-row",
                    )
                    _handle_table_selection(df_watch, ev_watch, tf, f"tbl_watch_{tf}")

                if show_near:
                    df_near = near_misses_to_dataframe(evals, confluence_by_sym=conf_map)
                    st.subheader(f"Near Misses ({len(df_near)})")
                    if df_near.empty:
                        st.write("No stocks failed exactly 1 required rule.")
                    else:
                        ev_near = st.dataframe(
                            df_near,
                            width="stretch",
                            hide_index=True,
                            key=f"tbl_near_{tf}",
                            on_select="rerun",
                            selection_mode="single-row",
                        )
                        _handle_table_selection(df_near, ev_near, tf, f"tbl_near_{tf}")

                inline_target = st.session_state.get("inline_chart_target")
                if inline_target and inline_target[1] == tf:
                    sel_sym, sel_tf = inline_target
                    st.divider()
                    hc1, hc2, hc3, hc4 = st.columns([2.2, 1.2, 1.2, 0.8])
                    hc1.subheader(f"Selected Chart: {sel_sym} [{sel_tf}]")
                    inline_engine = hc2.selectbox(
                        "Engine",
                        ["TradingView Lightweight", "Plotly"],
                        index=0,
                        key=f"inline_eng_{tf}",
                    )
                    inline_pivot = hc3.selectbox(
                        "Pivots",
                        ["Auto", "Daily", "Weekly", "Monthly", "Off"],
                        index=0,
                        key=f"inline_piv_{tf}",
                    )
                    if hc4.button("✕ Close", key=f"close_inline_{tf}"):
                        st.session_state["inline_chart_target"] = None
                        st.rerun()
                    _render_symbol_chart_panel(
                        chosen_sym=sel_sym,
                        chosen_tf=sel_tf,
                        state=state,
                        runtime_cfg=runtime_cfg,
                        results_by_tf=results_by_tf,
                        asof_dt=asof_dt,
                        closed_only=closed_only,
                        bars_to_show=110,
                        chart_engine=inline_engine,
                        pivot_mode=inline_pivot,
                        key_prefix=f"inline_{tf}",
                    )

        if state["no_data"] or any(state["skipped_short"].values()) or state["invalid_syms"] or state["unmapped"]:
            with st.expander("Skipped / Diagnostics"):
                if state["unmapped"]:
                    st.write("**Unmapped symbols:**", ", ".join(state["unmapped"]))
                if state["no_data"]:
                    st.write("**No data returned:**", ", ".join(state["no_data"]))
                for tf, syms in state["skipped_short"].items():
                    if syms:
                        st.write(f"**Skipped (<{runtime_cfg['min_bars']} bars) on {tf}:**", ", ".join(syms))
                if state["invalid_syms"]:
                    st.json(state["invalid_syms"])

    with tab_chart:
        # Prioritize passing, coiling watchlist & near-miss symbols at the top of the selector
        priority = list(dict.fromkeys(
            list(passing_by_sym.keys())
            + [e.symbol for tf in state["timeframes"] for e in results_by_tf.get(tf, []) if e.is_coiling_watchlist]
            + [e.symbol for tf in state["timeframes"] for e in results_by_tf.get(tf, []) if len(e.failed_rules) == 1]
            + state["valid_symbols"]
        ))
        default_sym = st.session_state.get("inspector_sym")
        sym_idx = priority.index(default_sym) if default_sym in priority else 0
        default_tf = st.session_state.get("inspector_tf")
        tf_idx = state["timeframes"].index(default_tf) if default_tf in state["timeframes"] else 0

        col_a, col_b, col_c, col_d, col_e = st.columns([1.8, 0.9, 1.0, 1.3, 1.2])
        chosen_sym = col_a.selectbox("Symbol", priority, index=sym_idx)
        chosen_tf = col_b.selectbox("Timeframe", state["timeframes"], index=tf_idx)
        bars_to_show = col_c.slider("Bars to display", 50, 220, 110, step=10)
        chart_engine = col_d.selectbox("Chart Engine", ["TradingView Lightweight", "Plotly"], index=0)
        pivot_mode = col_e.selectbox("Pivot Points", ["Auto", "Daily", "Weekly", "Monthly", "Off"], index=0)

        _render_symbol_chart_panel(
            chosen_sym=chosen_sym,
            chosen_tf=chosen_tf,
            state=state,
            runtime_cfg=runtime_cfg,
            results_by_tf=results_by_tf,
            asof_dt=asof_dt,
            closed_only=closed_only,
            bars_to_show=bars_to_show,
            chart_engine=chart_engine,
            pivot_mode=pivot_mode,
            key_prefix="inspector",
        )

    with tab_log:
        log_path = Path(runtime_cfg["signals_log_csv"])
        st.subheader("Triggered Signals Log (`signals_log.csv`)")
        if log_path.exists():
            log_df = pd.read_csv(log_path)
            st.dataframe(log_df.iloc[::-1], width="stretch", hide_index=True)
            st.download_button(
                "Download signals_log.csv",
                data=log_path.read_bytes(),
                file_name="signals_log.csv",
                mime="text/csv",
            )
        else:
            st.write("No signals logged yet.")

        st.divider()
        st.subheader("Historical Backtest (Full History + 60-Day Report, Zero Look-Ahead)")
        if st.button("Run Backtest (Full + 60-Day) on Current Universe"):
            bt_bar = st.progress(0, text="Preparing backtest data (0%)...")
            bt_t0 = time.perf_counter()
            try:
                def _on_bt_progress(done: int, total: int, label: str) -> None:
                    pct = min(100, int(done * 100 / max(total, 1)))
                    bt_bar.progress(
                        min(1.0, done / max(total, 1)),
                        text=f"Backtesting {done}/{total} ({pct}%) — {label}",
                    )

                bt_provider = _get_cached_provider(
                    state["provider_name"],
                    str(runtime_cfg["cache_dir"]),
                    str(runtime_cfg.get("cache_format", "parquet")),
                )
                bt_syms, _ = bt_provider.prepare(state["valid_symbols"], refresh_cache=False)
                bt_report, bt_struct = run_backtest_suite(
                    bt_provider,
                    symbols=bt_syms,
                    cfg=runtime_cfg,
                    include_60d=True,
                    progress_callback=_on_bt_progress,
                )
                bt_bar.empty()
                st.session_state["bt_report"] = bt_report
                st.session_state["bt_struct"] = bt_struct
                st.session_state["bt_elapsed"] = time.perf_counter() - bt_t0
            except Exception as exc:
                bt_bar.empty()
                st.error(f"Backtest failed: {exc}")

        if st.session_state.get("bt_struct"):
            bt_struct = st.session_state["bt_struct"]
            if st.session_state.get("bt_elapsed") is not None:
                st.caption(f"Backtest completed in {st.session_state['bt_elapsed']:.1f}s")
            if "60d" in bt_struct:
                st.markdown("#### Last 60 Days Backtest Report (`1d`, `1h`, `15m`)")
                df_60 = backtest_summary_to_dataframe(bt_struct["60d"])
                if not df_60.empty:
                    st.dataframe(df_60, width="stretch", hide_index=True)
                else:
                    st.info("No 60-day backtest data available (insufficient bars for symbols).")
            if "full" in bt_struct:
                st.markdown("#### Full History Backtest Report (`1d`, `1h`)")
                df_full = backtest_summary_to_dataframe(bt_struct["full"])
                if not df_full.empty:
                    st.dataframe(df_full, width="stretch", hide_index=True)
                else:
                    st.info("No full-history backtest data available.")
            st.download_button(
                "Download Full + 60-Day Backtest Report (.txt)",
                data=st.session_state["bt_report"].encode("utf-8"),
                file_name="backtest_report.txt",
                mime="text/plain",
            )
            with st.expander("Detailed Text Report", expanded=True):
                st.code(st.session_state["bt_report"], language="text")

    if auto_refresh and not use_asof and is_market_open():
        @st.fragment(run_every=refresh_sec)
        def _auto_refresh_tick() -> None:
            last_ts = (st.session_state.get("scan_state") or {}).get("epoch", 0.0)
            if time.time() - last_ts >= refresh_sec:
                st.rerun(scope="app")

        _auto_refresh_tick()


if __name__ == "__main__":
    main()
