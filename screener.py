"""Real-time tight-coil momentum-breakout stock screener for US equities (NYSE/Nasdaq).

Data providers: Yahoo Finance (default, free) or Alpaca Market Data (optional, free Basic plan).
Timeframes: 15-minute, 1-hour (09:30-anchored session hours), daily, and weekly.
All times are US/Eastern and respect the NYSE holiday and early-close calendar.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np
import pandas as pd
import requests

from providers import (
    ET,
    AlpacaProvider,
    MarketDataProvider,
    RateLimiter,
    YFinanceProvider,
    bar_end_times,
    fetch_midsmall_symbols,
    fetch_nasdaq100_symbols,
    fetch_nasdaq_symbols,
    fetch_nyse_symbols,
    fetch_sp500_symbols,
    install_secret_redaction_filter,
    is_trading_day,
    normalize_us_symbol,
    now_et,
    read_symbol_lines,
    session_bounds,
    to_et,
    validate_candles,
)

# ---------------------------------------------------------------------------
# Central tunable configuration
# ---------------------------------------------------------------------------
CONFIG: Dict[str, Any] = {
    "ema_periods": (9, 21, 50, 200),
    "atr_period": 14,
    "min_bars": 210,
    "lookback_days": {
        "15m": 60,
        "1h": 180,
        "1d": 500,
        "1w": 1800,
    },
    "backtest_lookback_days": {
        "15m": 60,
        "1h": 365,
        "1d": 1000,
        "1w": 2500,
    },
    "backtest_60d_window_days": 60,
    # Backtest realism controls (Fix 13): entry timing, round-trip costs, and per-symbol cooldowns.
    "backtest": {
        "entry_mode": "next_open",   # "next_open" (bar after signal) or "close" (signal bar close)
        "cost_bps": 5.0,             # round-trip commission + spread/slippage in bps (5 bps = 0.05%; raise for small caps)
        "dedup_bars": {"1w": 4, "1d": 5, "1h": 8, "15m": 12},
        "benchmark_symbol": "SPY",   # S&P 500 ETF used for excess returns and relative strength
    },
    "strong_close_min": 0.70,
    "contraction_ratio_max": 1.05,
    "contraction_baseline_bars": 30,
    "contraction_metric": "range",  # "range" (bar range) or "atr"
    "require_fresh_breakout": True,
    "fresh_breakout_lookback": 5,  # reject if any of the prior N bars already broke its N-bar high
    "breakout_mode": "both",       # "horizontal", "wedge", or "both"
    "watchlist_max_dist_pct": 2.0, # max % below breakout level for Coiling Watchlist
    # Require fresh_breakout inside Watchlist too so stale post-breakout names don't rank #1.
    "watchlist_require_fresh": True,
    "wedge": {
        "min_age": 4,
        "max_age": 60,
        "min_low_ratio": 0.995,          # late-half low >= 99.5% of early-half low (converging support)
        "max_range_contraction": 0.85,   # late-half avg bar range <= 85% of early-half avg bar range
    },
    "volume_mult_min": 1.5,
    "volume_avg_bars": 20,
    "bonus": {
        "ema_hug_pct": 1.0,           # % distance of coil closes from EMA9
        "ema_hug_min_fraction": 0.60, # fraction of coil bars hugging EMA9
        "ema_spread_max_pct": 1.0,    # |EMA9 - EMA21| / close %
        "flat_top_band_pct": 0.30,    # (max coil high - min coil high) / max coil high %
        "expansion_mult_min": 1.50,   # breakout range >= 1.5x avg coil range
    },
    "timeframes": {
        "15m": {
            "trend_mode": "ema_stack",  # EMA9 > EMA21 > EMA50 > EMA200
            "ema_rising_lookback": 10,
            "breakout_lookback": 40,
            "max_ext_ema21_pct": 3.0,
            "coil_bars": 12,
            "coil_max_range_pct": 1.5,
            "require_coil": True,
        },
        "1h": {
            "trend_mode": "ema_stack",  # EMA9 > EMA21 > EMA50 > EMA200
            "ema_rising_lookback": 10,
            "breakout_lookback": 20,
            "max_ext_ema21_pct": 6.0,
            "coil_bars": 8,
            "coil_max_range_pct": 3.5,
            "require_coil": True,
        },
        "1d": {
            "trend_mode": "close_above_50_200",  # close > EMA50 > EMA200
            "ema_rising_lookback": 5,
            "breakout_lookback": 60,
            "max_ext_ema21_pct": 13.0,
            "coil_bars": 10,
            "coil_max_range_pct": 6.0,
            "require_coil": False,  # Bonus on 1d by default, switchable here
        },
        "1w": {
            "trend_mode": "close_above_50_200",  # close > EMA50 > EMA200 (IPO fallback when < min_bars)
            "ema_rising_lookback": 4,
            "breakout_lookback": 26,
            "max_ext_ema21_pct": 25.0,
            "coil_bars": 6,
            "coil_max_range_pct": 12.0,
            "require_coil": False,  # Bonus on 1w by default, switchable here
        },
    },
    # Alpaca Market Data limits (free Basic plan: 200 requests/minute).
    "rate_limit": {
        "min_interval_sec": 0.05,
        "max_per_second": 8,
        "max_per_minute": 190,
        "max_retries": 4,
        "retry_base_delay": 1.5,
    },
    # Regular NYSE/Nasdaq session (US/Eastern). Holidays & 13:00 early closes come from providers' calendar.
    "market_hours": {
        "open_hour": 9,
        "open_minute": 30,
        "close_hour": 16,
        "close_minute": 0,
    },
    # Pre-scan liquidity gate evaluated on daily bars (requires the 1d timeframe in the scan).
    "liquidity": {
        "enabled": True,
        "min_price": 5.0,
        "min_avg_dollar_volume": 10_000_000.0,  # 20-day average close*volume, USD
        "avg_bars": 20,
    },
    "default_scan_interval_sec": 180,
    # Wait N seconds after a completed 15m/1h bar close before querying REST (limits per-boundary polling).
    "rest_bar_delay_seconds": 5,
    "cache_dir": "cache",
    "cache_format": "parquet",
    "signals_log_csv": "signals_log.csv",
    # The GitHub Pages exporter keeps its own log so local dashboard/CLI scans never mix into site results.
    "site_signals_log_csv": "site_signals_log.csv",
    # Universe files (refreshed from Wikipedia; bundled snapshots in universe/ are used offline).
    "default_sp500_file": "sp500_symbols.txt",
    "default_nasdaq100_file": "nasdaq100_symbols.txt",
    "default_midsmall_file": "midsmall_symbols.txt",
    "default_nyse_file": "nyse_symbols.txt",
    "default_nasdaq_file": "nasdaq_symbols.txt",
    # Adaptive 3..N bar coil lookback minimum & recent-IPO bar warmup thresholds.
    "coil_min_bars": 3,
    "min_daily_ipo_bars": 60,
    "min_weekly_bars": 40,
}

DEFAULT_SYMBOLS: List[str] = [
    # Liquid large caps across sectors (default when no universe/symbols file is given).
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "TSLA", "BRK.B", "JPM",
    "V", "MA", "LLY", "UNH", "XOM", "COST", "WMT", "HD", "PG", "JNJ",
    "NFLX", "ORCL", "CRM", "AMD", "ADBE", "QCOM", "TXN", "INTU", "NOW", "PANW",
    "CRWD", "ANET", "MU", "AMAT", "LRCX", "KLAC", "PLTR", "UBER", "BKNG", "ISRG",
    "GE", "CAT", "DE", "LMT", "GS", "MS", "AXP", "BLK", "CVX", "LIN",
]

logger = logging.getLogger("screener")


@dataclass
class RuleEval:
    """Evaluation result for a single symbol and timeframe on a given bar."""

    symbol: str
    timeframe: str
    timestamp: pd.Timestamp
    close: float
    pct_change: float
    ext_ema21_pct: float
    breakout_level: float
    coil_width_pct: float
    coil_bars: int
    contraction_ratio: float
    strong_close_ratio: float
    vol_ratio: float
    passed_required: bool
    failed_rules: List[str] = field(default_factory=list)
    rule_details: Dict[str, str] = field(default_factory=dict)
    bonuses: Dict[str, bool] = field(default_factory=dict)
    quality_score: int = 0
    is_new: bool = False
    setup_type: str = "horizontal"
    wedge_coords: Optional[Dict[str, Any]] = None
    is_coiling_watchlist: bool = False
    dist_to_breakout_pct: float = 0.0
    is_forming: bool = False
    confirmed: Optional[bool] = None
    rvol_ratio: Optional[float] = None
    coil_low: float = 0.0
    risk_pct: float = 0.0
    coil_dry_vol: bool = False
    coil_vol_ratio: float = 1.0
    is_tight_coil: bool = False
    is_fresh: bool = True
    readiness_score: int = 0
    rsi14: Optional[float] = None


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    install_secret_redaction_filter()
    # Keep third-party HTTP/SDK chatter quiet unless verbose.
    if not verbose:
        logging.getLogger("urllib3").setLevel(logging.WARNING)
        logging.getLogger("yfinance").setLevel(logging.ERROR)


def load_symbols_file(path: Path) -> List[str]:
    """Read a symbol list (one per line or comma/space separated; ``#`` comments ignored).

    Tickers are normalized to the internal form: upper-case with dotted class shares (``BRK-B`` -> ``BRK.B``).
    A trailing ``.US`` suffix (TradingView/Stooq style) is stripped.
    """
    if not path.exists():
        raise FileNotFoundError(f"Symbols file not found: {path}")
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"(?im)\.US\b", "", text)
    text = re.sub(r"(?im)\b(?:NASDAQ|NYSE|AMEX|ARCA|BATS):", "", text)
    return read_symbol_lines(text)


def is_market_open(now: Optional[dt.datetime] = None, cfg: Dict[str, Any] = CONFIG) -> bool:
    """Return True during the regular NYSE session (09:30-16:00 ET, 13:00 on early-close days, closed on holidays)."""
    cur = to_et(now or now_et())
    if not is_trading_day(cur.date()):
        return False
    open_dt, close_dt = session_bounds(cur.date())
    return open_dt <= cur <= close_dt


def bar_close_dt(
    bar_ts: pd.Timestamp,
    timeframe: str,
    cfg: Dict[str, Any] = CONFIG,
) -> dt.datetime:
    """Return the US/Eastern datetime at which ``bar_ts`` completes closing.

    Session-aware: the 15:30 1h bar closes at 16:00, bars on 13:00 early-close days close at 13:00, and a
    weekly bar closes at the final session of its week (Thursday when Friday is a holiday).
    """
    if timeframe not in ("15m", "1h", "1d", "1w"):
        raise ValueError(f"Unsupported timeframe: {timeframe}")
    ts = pd.Timestamp(bar_ts)
    ts = ts.tz_localize(ET) if ts.tzinfo is None else ts.tz_convert(ET)
    return bar_end_times(pd.DatetimeIndex([ts]), timeframe)[0]


def is_bar_closed_at(
    bar_ts: pd.Timestamp,
    timeframe: str,
    now: Optional[dt.datetime] = None,
    cfg: Dict[str, Any] = CONFIG,
) -> bool:
    """Return True if ``bar_ts`` has completed closing as of ``now`` (US/Eastern)."""
    cur = to_et(now or now_et())
    return cur >= bar_close_dt(bar_ts, timeframe, cfg)


def drop_open_bar(
    df: pd.DataFrame,
    timeframe: str,
    now: Optional[dt.datetime] = None,
    cfg: Dict[str, Any] = CONFIG,
) -> pd.DataFrame:
    """Drop the latest bar if it is still forming as of ``now`` (US/Eastern).

    Handles US session boundaries explicitly:
    - 15m: bar at T covers [T, T+15m), closed when now >= T+15m.
    - 1h:  bars at 09:30..14:30 cover 60m; the 15:30 bar covers [15:30, 16:00) (30m).
    - 1d:  daily bar closes at 16:00 ET (13:00 on early-close days).
    """
    if df is None or df.empty:
        return df
    if not is_bar_closed_at(df.index[-1], timeframe, now=now, cfg=cfg):
        return df.iloc[:-1]
    return df


def reconstruct_daily_asof(
    daily_df: pd.DataFrame,
    intraday_df: Optional[pd.DataFrame],
    asof: dt.datetime,
) -> pd.DataFrame:
    """Rebuild the ``asof`` date daily bar from intraday candles up to ``asof`` to prevent look-ahead."""
    if daily_df is None or daily_df.empty or intraday_df is None or intraday_df.empty:
        return daily_df
    asof_date = asof.date()
    day_intraday = intraday_df[(intraday_df.index.date == asof_date) & (intraday_df.index <= pd.Timestamp(asof))]
    if day_intraday.empty:
        return daily_df
    day_ts = pd.Timestamp(asof_date, tz=ET)
    out = daily_df.copy()
    out.loc[day_ts, ["open", "high", "low", "close", "volume"]] = [
        float(day_intraday["open"].iloc[0]),
        float(day_intraday["high"].max()),
        float(day_intraday["low"].min()),
        float(day_intraday["close"].iloc[-1]),
        float(day_intraday["volume"].sum()),
    ]
    return out.sort_index()


def compute_indicators(df: pd.DataFrame, cfg: Dict[str, Any] = CONFIG) -> pd.DataFrame:
    """Add EMA 9/21/50/200, True Range, ATR(14), bar range, and 20-bar avg volume."""
    out = df.copy()
    for span in cfg["ema_periods"]:
        out[f"ema{span}"] = out["close"].ewm(span=span, adjust=False).mean()

    prev_close = out["close"].shift(1)
    tr = pd.concat(
        [
            out["high"] - out["low"],
            (out["high"] - prev_close).abs(),
            (out["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["tr"] = tr
    out["atr14"] = tr.ewm(alpha=1.0 / cfg["atr_period"], adjust=False).mean()
    out["bar_range"] = out["high"] - out["low"]
    out["vol_avg20"] = out["volume"].shift(1).rolling(cfg["volume_avg_bars"]).mean()

    delta = out["close"].diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss = (-delta).clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rs = gain / loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = rsi.where(loss > 0.0, np.where(gain > 0.0, 100.0, 50.0))
    out["rsi14"] = rsi
    return out


def _detect_wedge_breakout(
    df_ind: pd.DataFrame,
    idx: int,
    n_bo: int,
    cfg: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Detect a fresh close breaking above a descending wedge/flag upper trendline."""
    w_cfg = cfg.get("wedge", {})
    min_age = int(w_cfg.get("min_age", 4))
    max_age = int(w_cfg.get("max_age", 20))
    min_low_ratio = float(w_cfg.get("min_low_ratio", 0.995))
    max_rng_contr = float(w_cfg.get("max_range_contraction", 0.85))

    if idx < n_bo + 1:
        return None

    sub_highs = df_ind["high"].iloc[idx - n_bo : idx].to_numpy(dtype=float)
    peak_rel = int(np.argmax(sub_highs))
    peak_idx = (idx - n_bo) + peak_rel
    age = idx - peak_idx
    if age < min_age or age > max_age:
        return None

    peak_h = float(df_ind["high"].iloc[peak_idx])
    best_slope: Optional[float] = None
    best_k = peak_idx + 2
    for k in range(peak_idx + 2, idx):
        slope = (float(df_ind["high"].iloc[k]) - peak_h) / (k - peak_idx)
        if best_slope is None or slope > best_slope:
            best_slope = slope
            best_k = k

    if best_slope is None or best_slope >= 0:
        return None

    trendline_today = peak_h + best_slope * age
    prev_line = peak_h + best_slope * (age - 1)
    c = float(df_ind["close"].iloc[idx])
    prev_c = float(df_ind["close"].iloc[idx - 1])
    prev_h = float(df_ind["high"].iloc[idx - 1])

    if not (c > trendline_today and c > prev_h and prev_c <= prev_line + 1e-6):
        return None

    mid = peak_idx + age // 2
    if mid <= peak_idx or mid >= idx:
        return None
    low_early = float(df_ind["low"].iloc[peak_idx:mid].min())
    low_late = float(df_ind["low"].iloc[mid:idx].min())
    if low_late < low_early * min_low_ratio:
        return None

    rng_early = float(df_ind["bar_range"].iloc[peak_idx:mid].mean())
    rng_late = float(df_ind["bar_range"].iloc[mid:idx].mean())
    rng_ratio = rng_late / rng_early if rng_early > 0 else float("inf")
    if rng_ratio > max_rng_contr:
        return None

    return {
        "line_today": trendline_today,
        "peak_idx": peak_idx,
        "peak_high": peak_h,
        "touch_idx": best_k,
        "low_early": low_early,
        "low_late": low_late,
        "rng_ratio": rng_ratio,
        "age": age,
    }


def compute_same_tod_rvol(
    intraday_15m: Optional[pd.DataFrame],
    target_ts: pd.Timestamp,
    sessions: int = 20,
) -> Optional[float]:
    """Compute time-of-day adjusted relative volume using cumulative 15m volume up to ``target_ts.time()``."""
    if intraday_15m is None or intraday_15m.empty or not isinstance(intraday_15m.index, pd.DatetimeIndex):
        return None
    ts_et = target_ts.tz_localize(ET) if target_ts.tzinfo is None else target_ts.tz_convert(ET)
    t_date = ts_et.date()
    t_time = ts_et.time()

    sub = intraday_15m[(intraday_15m.index.date <= t_date) & (intraday_15m.index.time <= t_time)]
    if sub.empty:
        return None
    daily_cum = sub["volume"].groupby(sub.index.date).sum()
    if t_date not in daily_cum.index:
        return None
    cur_cum = float(daily_cum.loc[t_date])
    prior = daily_cum[daily_cum.index < t_date].tail(max(1, int(sessions)))
    if prior.empty:
        return None
    mean_prior = float(prior.mean())
    if mean_prior <= 0:
        return None
    return cur_cum / mean_prior


def evaluate_bar_at(
    df_ind: pd.DataFrame,
    idx: int,
    symbol: str,
    timeframe: str,
    cfg: Dict[str, Any] = CONFIG,
    require_volume: bool = False,
    require_coil_override: Optional[bool] = None,
    eval_now: Optional[dt.datetime] = None,
    intraday_15m_df: Optional[pd.DataFrame] = None,
) -> Optional[RuleEval]:
    """Evaluate all required and bonus breakout rules at bar index ``idx`` without look-ahead."""
    tf_cfg = cfg["timeframes"][timeframe]
    coil_k = int(tf_cfg["coil_bars"])
    min_k = min(coil_k, max(2, int(cfg.get("coil_min_bars", 3))))
    base_bars = int(cfg["contraction_baseline_bars"])
    n_rise = int(tf_cfg["ema_rising_lookback"])
    n_bo = int(tf_cfg["breakout_lookback"])
    if timeframe == "1d":
        min_bars_req = min(int(cfg["min_bars"]), int(cfg.get("min_daily_ipo_bars", 60)))
    elif timeframe == "1w":
        min_bars_req = min(int(cfg["min_bars"]), int(cfg.get("min_weekly_bars", 40)))
    else:
        min_bars_req = int(cfg["min_bars"])
    needed = max(min_bars_req, min_k + base_bars + 1, n_bo + 1, n_rise + 1)

    if idx < needed - 1 or idx >= len(df_ind):
        return None

    row = df_ind.iloc[idx]
    prev_row = df_ind.iloc[idx - 1]
    close = float(row["close"])
    high = float(row["high"])
    low = float(row["low"])
    volume = float(row["volume"])
    ema9 = float(row["ema9"])
    ema21 = float(row["ema21"])
    ema50 = float(row["ema50"])
    ema200 = float(row["ema200"])

    if close <= 0 or ema21 <= 0:
        return None

    pct_change = (close - float(prev_row["close"])) / float(prev_row["close"]) * 100.0
    ext_ema21_pct = (close - ema21) / ema21 * 100.0

    # 1. Trend (for recent IPOs/shorter histories on 1d/1w < min_bars, validate against EMA50 / EMA21 cleanly)
    is_ipo_short = timeframe in ("1d", "1w") and (idx + 1 < int(cfg["min_bars"]))
    if tf_cfg["trend_mode"] == "ema_stack":
        trend_ok = ema9 > ema21 > ema50 > ema200
        trend_detail = f"EMA9={ema9:.2f},21={ema21:.2f},50={ema50:.2f},200={ema200:.2f}"
    elif is_ipo_short:
        if idx + 1 >= 50:
            trend_ok = close > ema50
            trend_detail = f"C={close:.2f},EMA50={ema50:.2f} (IPO<{cfg['min_bars']}b)"
        else:
            trend_ok = close > ema21
            trend_detail = f"C={close:.2f},EMA21={ema21:.2f} (young<{cfg['min_bars']}b)"
    else:
        trend_ok = close > ema50 > ema200
        trend_detail = f"C={close:.2f},EMA50={ema50:.2f},EMA200={ema200:.2f}"

    # 2. EMAs rising
    ema21_prev = float(df_ind["ema21"].iloc[idx - n_rise])
    ema50_prev = float(df_ind["ema50"].iloc[idx - n_rise])
    emas_rising_ok = (ema21 > ema21_prev) and (ema50 > ema50_prev)
    rising_detail = (
        f"EMA21 {ema21_prev:.2f}->{ema21:.2f}, EMA50 {ema50_prev:.2f}->{ema50:.2f} ({n_rise}b)"
    )

    # 3. Breakout: horizontal N-bar high and/or descending wedge/flag upper trendline
    horiz_level = float(df_ind["high"].iloc[idx - n_bo : idx].max())
    horiz_ok = close > horiz_level
    wedge_info = _detect_wedge_breakout(df_ind, idx, n_bo=n_bo, cfg=cfg)
    wedge_ok = wedge_info is not None

    b_mode = str(cfg.get("breakout_mode", "both")).lower()
    if b_mode == "horizontal":
        breakout_ok = horiz_ok
        setup_type = "horizontal"
        breakout_level = horiz_level
        breakout_detail = f"actual={close:.2f}, need > {n_bo}bH={horiz_level:.2f}"
    elif b_mode == "wedge":
        breakout_ok = wedge_ok
        setup_type = "wedge"
        breakout_level = float(wedge_info["line_today"]) if wedge_info else horiz_level
        breakout_detail = (
            f"actual={close:.2f}, wedgeLine={breakout_level:.2f} (peak={wedge_info['peak_high']:.2f}, contr={wedge_info['rng_ratio']:.2f})"
            if wedge_info
            else f"no converging wedge breakout (60/NbH={horiz_level:.2f})"
        )
    else:  # "both"
        if horiz_ok:
            breakout_ok = True
            setup_type = "horizontal"
            breakout_level = horiz_level
            breakout_detail = f"actual={close:.2f}, need > {n_bo}bH={horiz_level:.2f}"
        elif wedge_ok and wedge_info is not None:
            breakout_ok = True
            setup_type = "wedge"
            breakout_level = float(wedge_info["line_today"])
            breakout_detail = (
                f"actual={close:.2f} > wedgeLine={breakout_level:.2f} "
                f"(peak={wedge_info['peak_high']:.2f}, contr={wedge_info['rng_ratio']:.2f})"
            )
        else:
            breakout_ok = False
            setup_type = "horizontal"
            breakout_level = horiz_level
            breakout_detail = f"actual={close:.2f}, need > {n_bo}bH={horiz_level:.2f} or wedge"

    wedge_coords: Optional[Dict[str, Any]] = None
    if wedge_info is not None:
        p_idx = wedge_info["peak_idx"]
        wedge_coords = {
            "x_start": df_ind.index[p_idx],
            "x_end": df_ind.index[idx],
            "upper_y0": wedge_info["peak_high"],
            "upper_y1": wedge_info["line_today"],
            "lower_y0": wedge_info["low_early"],
            "lower_y1": wedge_info["low_late"],
        }

    # 3b. Fresh breakout check: ensure recent prior bars hadn't already broken out
    fresh_lb = int(cfg.get("fresh_breakout_lookback", 5))
    prior_bo_bar: Optional[str] = None
    if fresh_lb > 0 and idx - n_bo - fresh_lb >= 0:
        for prev_i in range(idx - fresh_lb, idx):
            prev_c = float(df_ind["close"].iloc[prev_i])
            prev_hi = float(df_ind["high"].iloc[prev_i - n_bo : prev_i].max())
            if prev_c > prev_hi:
                prior_bo_bar = df_ind.index[prev_i].strftime("%Y-%m-%d %H:%M") if timeframe not in ("1d", "1w") else df_ind.index[prev_i].strftime("%Y-%m-%d")
                break
    fresh_ok = prior_bo_bar is None
    fresh_detail = (
        f"no prior breakout in last {fresh_lb}b"
        if fresh_ok
        else f"already broke out on {prior_bo_bar}"
    )

    # 4. Not extended above EMA21
    max_ext = float(tf_cfg["max_ext_ema21_pct"])
    not_ext_ok = ext_ema21_pct <= max_ext
    ext_detail = f"actual={ext_ema21_pct:.2f}%, need <= {max_ext:.1f}%"

    # 5. Strong close
    bar_rng = high - low
    strong_close_ratio = (close - low) / bar_rng if bar_rng > 0 else 0.0
    strong_min = float(cfg["strong_close_min"])
    strong_ok = strong_close_ratio >= strong_min
    strong_detail = f"actual={strong_close_ratio:.2f}, need >= {strong_min:.2f}"

    # 6 & 7. Tight coil across adaptive 3..N bars (prefers full N if tight, else longest tight K in [3..N])
    max_coil_pct = float(tf_cfg["coil_max_range_pct"])
    max_contraction = float(cfg["contraction_ratio_max"])
    metric_col = "atr14" if cfg["contraction_metric"] == "atr" else "bar_range"
    max_valid_k = min(coil_k, idx - base_bars)
    fallback_k = max(min_k, max_valid_k)

    def _eval_coil_window(k: int) -> Tuple[pd.DataFrame, pd.DataFrame, float, float, float, float, float, bool, bool]:
        c_df = df_ind.iloc[idx - k : idx]
        b_df = df_ind.iloc[idx - k - base_bars : idx - k]
        c_hi = float(c_df["high"].max())
        c_lo = float(c_df["low"].min())
        c_w = (c_hi - c_lo) / close * 100.0
        r_ok = c_w <= max_coil_pct
        c_m = float(c_df[metric_col].mean())
        b_m = float(b_df[metric_col].mean()) if not b_df.empty else 0.0
        contr = c_m / b_m if b_m > 0 else float("inf")
        k_ok = contr < max_contraction
        return c_df, b_df, c_hi, c_lo, c_w, contr, float(c_df["high"].min()), r_ok, k_ok

    chosen = None
    for cand_k in range(max(min_k, max_valid_k), min_k - 1, -1):
        res_k = _eval_coil_window(cand_k)
        if cand_k == max(min_k, max_valid_k):
            default_res = (cand_k, res_k)
        if res_k[7] and res_k[8]:
            chosen = (cand_k, res_k)
            break

    if chosen is None:
        chosen_k, res_k = default_res
    else:
        chosen_k, res_k = chosen

    coil, baseline, coil_high, coil_low, coil_width_pct, contraction_ratio, coil_high_min, coil_range_ok, coil_contract_ok = res_k
    coil_k = chosen_k
    coil_range_detail = f"actual={coil_width_pct:.2f}%, need <= {max_coil_pct:.1f}% ({coil_k}b)"
    contract_detail = f"actual={contraction_ratio:.2f}, need < {max_contraction:.2f}"

    # Volume check (optional flag): on forming bars, prefer time-of-day adjusted RVol from 15m cumulative volume
    vol_avg = float(row["vol_avg20"]) if pd.notna(row["vol_avg20"]) else 0.0
    vol_ratio = volume / vol_avg if vol_avg > 0 else 0.0

    bar_ts = df_ind.index[idx]
    is_forming = (
        eval_now is not None
        and idx == len(df_ind) - 1
        and not is_bar_closed_at(bar_ts, timeframe, now=eval_now, cfg=cfg)
    )
    rvol_ratio: Optional[float] = None
    vol_src = df_ind if timeframe == "15m" else (intraday_15m_df if timeframe in ("1h", "1d") else None)
    if vol_src is not None and not vol_src.empty:
        # Last 15m bar of the session starts 15 minutes before the (possibly early) close.
        close_cap = session_bounds(bar_ts.date())[1] - dt.timedelta(minutes=1)
        if eval_now is not None and bar_ts.date() == to_et(eval_now).date():
            ref_ts = bar_ts if timeframe == "15m" else pd.Timestamp(min(to_et(eval_now), close_cap))
        else:
            ref_ts = bar_ts if timeframe == "15m" else pd.Timestamp(close_cap)
        rvol_ratio = compute_same_tod_rvol(vol_src, ref_ts, sessions=int(cfg["volume_avg_bars"]))

    effective_vol = rvol_ratio if (is_forming and rvol_ratio is not None) else vol_ratio
    vol_mult = float(cfg["volume_mult_min"])
    vol_ok = effective_vol > vol_mult
    if rvol_ratio is not None:
        vol_detail = f"RVol={rvol_ratio:.2f}x VolX={vol_ratio:.2f}x, need > {vol_mult:.1f}x"
    else:
        vol_detail = f"actual={vol_ratio:.2f}x, need > {vol_mult:.1f}x"

    # Bonus signals (3 structural bonuses -> quality score 0-3)
    bonus_cfg = cfg["bonus"]
    hug_pct = float(bonus_cfg["ema_hug_pct"])
    hug_frac = float(((coil["close"] - coil["ema9"]).abs() / coil["ema9"] * 100.0 <= hug_pct).mean())
    ema_spread_pct = abs(ema9 - ema21) / close * 100.0
    bonus_hug = (hug_frac >= float(bonus_cfg["ema_hug_min_fraction"])) and (
        ema_spread_pct <= float(bonus_cfg["ema_spread_max_pct"])
    )

    coil_high_min = float(coil["high"].min())
    flat_top_pct = (coil_high - coil_high_min) / coil_high * 100.0 if coil_high > 0 else float("inf")
    bonus_flat_top = flat_top_pct <= float(bonus_cfg["flat_top_band_pct"])

    avg_coil_range = float(coil["bar_range"].mean())
    expansion_ratio = bar_rng / avg_coil_range if avg_coil_range > 0 else 0.0
    bonus_expansion = expansion_ratio >= float(bonus_cfg["expansion_mult_min"])

    bonuses = {
        "hug_ema": bonus_hug,
        "flat_top": bonus_flat_top,
        "expansion": bonus_expansion,
        "volume": vol_ok,
    }
    if not (require_coil_override if require_coil_override is not None else tf_cfg["require_coil"]):
        bonuses["coil_range"] = coil_range_ok
        bonuses["coil_contraction"] = coil_contract_ok

    quality_score = int(bonus_hug) + int(bonus_flat_top) + int(bonus_expansion)

    require_coil = require_coil_override if require_coil_override is not None else bool(tf_cfg["require_coil"])
    checks: List[Tuple[str, bool, str]] = [
        ("trend", trend_ok, trend_detail),
        ("emas_rising", emas_rising_ok, rising_detail),
        ("breakout", breakout_ok, breakout_detail),
        ("not_extended", not_ext_ok, ext_detail),
        ("strong_close", strong_ok, strong_detail),
    ]
    if require_coil:
        checks.append(("coil_range", coil_range_ok, coil_range_detail))
        checks.append(("coil_contraction", coil_contract_ok, contract_detail))
    if cfg.get("require_fresh_breakout", False):
        checks.append(("fresh_breakout", fresh_ok, fresh_detail))
    if require_volume:
        checks.append(("volume", vol_ok, vol_detail))

    failed = [name for name, ok, _ in checks if not ok]
    # Note: breakout `volume` is optional unless --volume / require_volume=True is set,
    # and does NOT count toward `readiness_score` (Ready n/4 tracks only the 4 pre-breakout
    # coil tightness checks below). Format optional non-passing volume as WARN rather than FAIL
    # so rule_details stays consistent with failed_rules.
    vol_status = "PASS" if vol_ok else ("FAIL" if require_volume else "WARN (optional)")
    all_details = {
        "trend": f"{'PASS' if trend_ok else 'FAIL'} ({trend_detail})",
        "emas_rising": f"{'PASS' if emas_rising_ok else 'FAIL'} ({rising_detail})",
        "breakout": f"{'PASS' if breakout_ok else 'FAIL'} ({breakout_detail})",
        "fresh_breakout": f"{'PASS' if fresh_ok else 'FAIL'} ({fresh_detail})",
        "not_extended": f"{'PASS' if not_ext_ok else 'FAIL'} ({ext_detail})",
        "strong_close": f"{'PASS' if strong_ok else 'FAIL'} ({strong_detail})",
        "coil_range": f"{'PASS' if coil_range_ok else 'FAIL'} ({coil_range_detail})",
        "coil_contraction": f"{'PASS' if coil_contract_ok else 'FAIL'} ({contract_detail})",
        "volume": f"{vol_status} ({vol_detail})",
    }

    dist_to_breakout_pct = (breakout_level - close) / close * 100.0 if close > 0 else 0.0
    max_watch_dist = float(cfg.get("watchlist_max_dist_pct", 2.0))
    is_tight_coil = bool(coil_range_ok and coil_contract_ok)
    coil_avg_v = float(coil["volume"].mean()) if "volume" in coil.columns else 0.0
    base_avg_v = float(baseline["volume"].mean()) if "volume" in baseline.columns else 0.0
    coil_vol_ratio = coil_avg_v / base_avg_v if base_avg_v > 0 else 1.0
    coil_dry_vol = bool(base_avg_v > 0 and coil_avg_v < base_avg_v)

    entry_ref = close if breakout_ok else breakout_level
    risk_pct = (entry_ref - coil_low) / entry_ref * 100.0 if (entry_ref > 0 and coil_low > 0) else 0.0

    # Structural tightness readiness (0-4): quiet coil absorption + tight contraction + compact box + EMA9 hug.
    # Breakout volume is intentionally excluded from Ready n/4 (checked via vol_ratio/rvol_ratio separately).
    readiness_score = (
        int(contraction_ratio <= 0.85)
        + int(coil_width_pct <= max_coil_pct * 0.80)
        + int(coil_dry_vol)
        + int(hug_frac >= float(bonus_cfg["ema_hug_min_fraction"]))
    )

    watch_fresh_ok = (not cfg.get("require_fresh_breakout", False)) or (not cfg.get("watchlist_require_fresh", True)) or fresh_ok
    is_coiling_watchlist = (
        (not breakout_ok)
        and trend_ok
        and emas_rising_ok
        and not_ext_ok
        and coil_range_ok
        and coil_contract_ok
        and watch_fresh_ok
        and (0.0 <= dist_to_breakout_pct <= max_watch_dist)
    )

    return RuleEval(
        symbol=symbol,
        timeframe=timeframe,
        timestamp=df_ind.index[idx],
        close=close,
        pct_change=pct_change,
        ext_ema21_pct=ext_ema21_pct,
        breakout_level=breakout_level,
        coil_width_pct=coil_width_pct,
        coil_bars=coil_k,
        contraction_ratio=contraction_ratio,
        strong_close_ratio=strong_close_ratio,
        vol_ratio=vol_ratio,
        passed_required=(len(failed) == 0),
        failed_rules=failed,
        rule_details=all_details,
        bonuses=bonuses,
        quality_score=quality_score,
        setup_type=setup_type,
        wedge_coords=wedge_coords,
        is_coiling_watchlist=is_coiling_watchlist,
        dist_to_breakout_pct=dist_to_breakout_pct,
        is_forming=is_forming,
        confirmed=(not is_forming),
        rvol_ratio=rvol_ratio,
        coil_low=coil_low,
        risk_pct=risk_pct,
        coil_dry_vol=coil_dry_vol,
        coil_vol_ratio=coil_vol_ratio,
        is_tight_coil=is_tight_coil,
        is_fresh=fresh_ok,
        readiness_score=readiness_score,
        rsi14=(float(row["rsi14"]) if "rsi14" in df_ind.columns and pd.notna(row["rsi14"]) else None),
    )


def evaluate_latest_bar(
    df: pd.DataFrame,
    symbol: str,
    timeframe: str,
    cfg: Dict[str, Any] = CONFIG,
    closed_only: bool = False,
    now: Optional[dt.datetime] = None,
    require_volume: bool = False,
    require_coil_override: Optional[bool] = None,
    intraday_15m_df: Optional[pd.DataFrame] = None,
) -> Optional[RuleEval]:
    """Drop open bar if requested, compute indicators, and evaluate the latest bar."""
    work = drop_open_bar(df, timeframe, now=now, cfg=cfg) if closed_only else df
    if timeframe == "1d":
        min_req = min(int(cfg["min_bars"]), int(cfg.get("min_daily_ipo_bars", 60)))
    elif timeframe == "1w":
        min_req = min(int(cfg["min_bars"]), int(cfg.get("min_weekly_bars", 40)))
    else:
        min_req = int(cfg["min_bars"])
    if work is None or len(work) < min_req:
        return None
    df_ind = compute_indicators(work, cfg)
    return evaluate_bar_at(
        df_ind,
        len(df_ind) - 1,
        symbol=symbol,
        timeframe=timeframe,
        cfg=cfg,
        require_volume=require_volume,
        require_coil_override=require_coil_override,
        eval_now=now,
        intraday_15m_df=intraday_15m_df,
    )


def send_telegram_alert(text: str, parse_mode: Optional[str] = None) -> bool:
    """Send a Telegram notification if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        logger.debug("Telegram alert skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.warning("Telegram alert failed: %s", exc)
        return False


def append_signals_log(
    csv_path: Path,
    evals: Sequence[RuleEval],
    recorded_keys: Optional[Set[Tuple[str, str, str]]] = None,
    scan_ts: Optional[dt.datetime] = None,
    cfg: Dict[str, Any] = CONFIG,
    all_evals: Optional[Sequence[RuleEval]] = None,
) -> Dict[str, List[Dict[str, str]]]:
    """Append newly triggered signals and reconcile forming -> True/faded confirmation status."""
    transitions: Dict[str, List[Dict[str, str]]] = {"confirmed": [], "faded": []}
    existing_rows: List[Dict[str, str]] = []
    existing_keys: Set[Tuple[str, str, str]] = set(recorded_keys or set())
    changed = False

    def _norm_conf(raw_val: Optional[str]) -> str:
        s = str(raw_val or "").strip()
        if not s:
            return "True"
        if s.lower() == "true":
            return "True"
        if s.lower() == "false":
            return "False"
        if s.lower() == "faded":
            return "faded"
        return s

    _conf_rank = {"True": 3, "False": 2, "faded": 1}

    if csv_path.exists():
        try:
            deduped: Dict[Tuple[str, str, str], Dict[str, str]] = {}
            raw_count = 0
            with csv_path.open("r", encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh)
                for r in reader:
                    raw_count += 1
                    conf_norm = _norm_conf(r.get("confirmed"))
                    if r.get("confirmed") is None or str(r.get("confirmed", "")).strip() != conf_norm:
                        changed = True
                    row_d = {
                        "timestamp": str(r.get("timestamp", "")).strip(),
                        "timeframe": str(r.get("timeframe", "")).strip(),
                        "symbol": str(r.get("symbol", "")).strip(),
                        "close": str(r.get("close", "")).strip(),
                        "confirmed": conf_norm,
                    }
                    key = (row_d["timestamp"], row_d["timeframe"], row_d["symbol"])
                    prev = deduped.get(key)
                    if prev is None:
                        deduped[key] = row_d
                    else:
                        changed = True
                        if _conf_rank.get(conf_norm, 0) >= _conf_rank.get(prev.get("confirmed", ""), 0):
                            deduped[key] = row_d
                    existing_keys.add(key)
                    if recorded_keys is not None:
                        recorded_keys.add(key)
            existing_rows = list(deduped.values())
            if len(existing_rows) < raw_count:
                changed = True
        except Exception:
            existing_rows = []

    if scan_ts is not None or all_evals is not None:
        eval_pool = list(all_evals if all_evals is not None else evals)
        by_tf_sym: Dict[Tuple[str, str], RuleEval] = {(e.timeframe, e.symbol): e for e in eval_pool}
        by_exact: Dict[Tuple[str, str, str], RuleEval] = {
            (e.timestamp.strftime("%Y-%m-%d %H:%M:%S%z"), e.timeframe, e.symbol): e for e in eval_pool
        }
        cur_dt = scan_ts or now_et()
        for row_d in existing_rows:
            if row_d.get("confirmed") != "False":
                continue
            try:
                r_ts = pd.Timestamp(dt.datetime.strptime(row_d["timestamp"], "%Y-%m-%d %H:%M:%S%z"))
            except Exception:
                continue
            tf = row_d["timeframe"]
            sym = row_d["symbol"]
            if not is_bar_closed_at(r_ts, tf, now=cur_dt, cfg=cfg):
                continue
            exact_ev = by_exact.get((row_d["timestamp"], tf, sym))
            if exact_ev is not None:
                if exact_ev.passed_required:
                    row_d["confirmed"] = "True"
                    row_d["close"] = f"{exact_ev.close:.2f}"
                    transitions["confirmed"].append(dict(row_d))
                else:
                    row_d["confirmed"] = "faded"
                    row_d["close"] = f"{exact_ev.close:.2f}"
                    transitions["faded"].append(dict(row_d))
                changed = True
            elif (tf, sym) in by_tf_sym:
                cur_ev = by_tf_sym[(tf, sym)]
                # Bar closed; check if the scan moved to a new bar or no longer passes
                if cur_ev.timestamp > r_ts:
                    # Wait: only mark faded if we didn't get closed confirmation; if moved on, it did not confirm in-scan
                    row_d["confirmed"] = "faded"
                    transitions["faded"].append(dict(row_d))
                    changed = True

    new_rows = [e for e in evals if e.is_new and e.passed_required]
    for e in new_rows:
        ts_str = e.timestamp.strftime("%Y-%m-%d %H:%M:%S%z")
        key = (ts_str, e.timeframe, e.symbol)
        if key in existing_keys:
            continue
        existing_keys.add(key)
        if recorded_keys is not None:
            recorded_keys.add(key)
        existing_rows.append(
            {
                "timestamp": ts_str,
                "timeframe": e.timeframe,
                "symbol": e.symbol,
                "close": f"{e.close:.2f}",
                "confirmed": "False" if e.is_forming else "True",
            }
        )
        changed = True

    if changed:
        tmp = csv_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=["timestamp", "timeframe", "symbol", "close", "confirmed"])
            writer.writeheader()
            writer.writerows(existing_rows)
        tmp.replace(csv_path)

    return transitions


def _format_bonuses(ev: RuleEval) -> str:
    tags = []
    if ev.bonuses.get("hug_ema"):
        tags.append("HUG")
    if ev.bonuses.get("flat_top"):
        tags.append("FLAT")
    if ev.bonuses.get("expansion"):
        tags.append("EXP")
    if ev.bonuses.get("volume"):
        tags.append("VOL")
    return ",".join(tags) if tags else "-"


def format_scan_report(
    results_by_tf: Dict[str, List[RuleEval]],
    timeframes: List[str],
    near_mode: bool = False,
    volume_mode: bool = False,
    closed_only: bool = False,
    scan_ts: Optional[dt.datetime] = None,
    no_data_symbols: Optional[List[str]] = None,
    skipped_short: Optional[Dict[str, List[str]]] = None,
    invalid_symbols: Optional[Dict[str, str]] = None,
    cfg: Dict[str, Any] = CONFIG,
) -> str:
    """Format multi-timeframe summary and per-timeframe tables for console output."""
    lines: List[str] = []
    ts_str = (scan_ts or now_et()).strftime("%Y-%m-%d %H:%M:%S %Z")
    mode_str = "CLOSED-BARS" if closed_only else "LIVE-FORMING"
    lines.append(f"\n=== Tight-Coil Breakout Screener ({ts_str} | {mode_str}) ===")
    if volume_mode and not closed_only:
        lines.append("Note: --volume active on forming bars; current bar volume is partial.")

    passing_by_sym: Dict[str, List[str]] = {}
    for tf in timeframes:
        for ev in results_by_tf.get(tf, []):
            if ev.passed_required:
                passing_by_sym.setdefault(ev.symbol, []).append(tf)

    n_tf = len(timeframes)
    all_tf = sorted(s for s, tfs in passing_by_sym.items() if len(tfs) == n_tf and n_tf > 1)
    two_tf = sorted((s, tfs) for s, tfs in passing_by_sym.items() if len(tfs) == 2 and n_tf > 2)
    one_tf = sorted((s, tfs) for s, tfs in passing_by_sym.items() if len(tfs) == 1)

    lines.append("\n--- Multi-Timeframe Summary ---")
    if n_tf > 1:
        lines.append(f"All {n_tf} TFs : {', '.join(all_tf) if all_tf else 'None'}")
    if n_tf > 2:
        two_str = ", ".join(f"{s} ({'+'.join(tfs)})" for s, tfs in two_tf)
        lines.append(f"2 TFs    : {two_str if two_str else 'None'}")
    one_str = ", ".join(f"{s} ({'+'.join(tfs)})" for s, tfs in one_tf)
    lines.append(f"1 TF     : {one_str if one_str else 'None'}")

    for tf in timeframes:
        ev_list = [e for e in results_by_tf.get(tf, []) if e.passed_required]
        ev_list.sort(key=lambda e: (-e.quality_score, -int(e.is_tight_coil), e.ext_ema21_pct, -e.pct_change))
        req_coil = cfg["timeframes"][tf]["require_coil"]
        lines.append(f"\n--- {tf} Breakouts ({len(ev_list)}) [coil={'REQ' if req_coil else 'BONUS'}] ---")
        if ev_list:
            header = (
                f"{'Symbol':<12} {'Setup':<6} {'Coil':<5} {'Close':>9} {'Chg%':>7} {'>EMA21%':>8} "
                f"{'Breakout':>9} {'Stop':>9} {'Risk%':>6} {'CoilW%':>7} {'CoilB':>5} {'Score':>5} {'VolX':>6} {'RVol':>6} {'Bonuses':<16} {'NEW'}"
            )
            lines.append(header)
            lines.append("-" * len(header))
            for e in ev_list:
                rvol_str = f"{e.rvol_ratio:>5.2f}x" if e.rvol_ratio is not None else "    - "
                coil_tag = "TIGHT" if e.is_tight_coil else "WIDE"
                new_tag = ("NEW(F)" if e.is_forming else "NEW") if e.is_new else ("(F)" if e.is_forming else "")
                lines.append(
                    f"{e.symbol:<12} {e.setup_type[:5].upper():<6} {coil_tag:<5} {e.close:>9.2f} {e.pct_change:>6.2f}% {e.ext_ema21_pct:>7.2f}% "
                    f"{e.breakout_level:>9.2f} {e.coil_low:>9.2f} {e.risk_pct:>5.2f}% {e.coil_width_pct:>6.2f}% {e.coil_bars:>5d} "
                    f"{e.quality_score:>3d}/3 {e.vol_ratio:>5.2f}x {rvol_str} {_format_bonuses(e):<16} {new_tag}"
                )
        else:
            lines.append("No stocks passed all required rules.")

        coil_watch = [e for e in results_by_tf.get(tf, []) if e.is_coiling_watchlist]
        coil_watch.sort(key=lambda e: (-e.readiness_score, e.dist_to_breakout_pct, e.contraction_ratio))
        lines.append(f"  Coiling Watchlist ({len(coil_watch)}, ready within {cfg.get('watchlist_max_dist_pct', 2.0):.1f}% of trigger):")
        if coil_watch:
            for e in coil_watch:
                dry_tag = f"DryVol({e.coil_vol_ratio:.2f}x)" if e.coil_dry_vol else f"Vol({e.coil_vol_ratio:.2f}x)"
                lines.append(
                    f"    {e.symbol:<12} Close={e.close:.2f} Trigger={e.breakout_level:.2f} "
                    f"Stop={e.coil_low:.2f} (Risk={e.risk_pct:.2f}%) "
                    f"({e.dist_to_breakout_pct:.2f}% away) CoilW={e.coil_width_pct:.2f}% "
                    f"Contr={e.contraction_ratio:.2f} Ready={e.readiness_score}/4 {dry_tag}"
                )
        else:
            lines.append("    None")

        if near_mode:
            near_list = [e for e in results_by_tf.get(tf, []) if len(e.failed_rules) == 1]
            near_list.sort(key=lambda e: (-e.quality_score, e.failed_rules[0], e.symbol))
            lines.append(f"  Near misses ({len(near_list)}, failed exactly 1 required rule):")
            if near_list:
                for e in near_list:
                    rule_name = e.failed_rules[0]
                    detail = e.rule_details.get(rule_name, "")
                    lines.append(
                        f"    {e.symbol:<12} Close={e.close:.2f} Score={e.quality_score}/3 "
                        f"Failed={rule_name} -> {detail}"
                    )
            else:
                lines.append("    None")

    if no_data_symbols:
        lines.append(f"\nNo data returned ({len(no_data_symbols)}): {', '.join(sorted(set(no_data_symbols)))}")
    if skipped_short:
        for tf, syms in skipped_short.items():
            if syms:
                lines.append(f"Skipped (<{cfg['min_bars']} bars) on {tf} ({len(syms)}): {', '.join(sorted(set(syms)))}")
    if invalid_symbols:
        lines.append("Skipped irregular candles:")
        for key, reason in sorted(invalid_symbols.items()):
            lines.append(f"  {key}: {reason}")

    return "\n".join(lines)


def build_provider(
    provider_name: str,
    cfg: Dict[str, Any] = CONFIG,
    feed: Optional[str] = None,
) -> MarketDataProvider:
    """Create the market data provider: ``yfinance`` (default) or ``alpaca``."""
    cache_dir = Path(cfg["cache_dir"])
    fmt = str(cfg.get("cache_format", "parquet"))
    if provider_name == "alpaca":
        rl_cfg = cfg["rate_limit"]
        limiter = RateLimiter(
            min_interval_sec=float(rl_cfg["min_interval_sec"]),
            max_per_second=int(rl_cfg["max_per_second"]),
            max_per_minute=int(rl_cfg["max_per_minute"]),
        )
        return AlpacaProvider(
            cache_dir=cache_dir,
            rate_limiter=limiter,
            max_retries=int(rl_cfg["max_retries"]),
            retry_base_delay=float(rl_cfg["retry_base_delay"]),
            cache_format=fmt,
            feed=feed,
        )
    if provider_name == "yfinance":
        return YFinanceProvider(cache_dir=cache_dir, cache_format=fmt)
    raise ValueError(f"Unknown provider: {provider_name} (choose yfinance or alpaca)")


def check_liquidity(daily_df: Optional[pd.DataFrame], cfg: Dict[str, Any] = CONFIG) -> Tuple[bool, str]:
    """Return (ok, detail) for the price / average-dollar-volume gate on completed daily bars."""
    liq = cfg.get("liquidity", {}) or {}
    if not liq.get("enabled", False) or daily_df is None or daily_df.empty:
        return True, "skipped"
    n = max(1, int(liq.get("avg_bars", 20)))
    tail = daily_df.tail(n + 1).iloc[:-1] if len(daily_df) > n else daily_df
    if tail.empty:
        return True, "skipped"
    last_close = float(daily_df["close"].iloc[-1])
    adv = float((tail["close"] * tail["volume"]).mean())
    min_px = float(liq.get("min_price", 0.0))
    min_adv = float(liq.get("min_avg_dollar_volume", 0.0))
    detail = f"price=${last_close:,.2f} (min ${min_px:,.2f}), avg$vol=${adv / 1e6:,.1f}M (min ${min_adv / 1e6:,.1f}M)"
    return (last_close >= min_px and adv >= min_adv), detail


def make_cli_progress_bar(prefix: str = "Scanning", stream: Any = None) -> Callable[[int, int, str], None]:
    """Return a progress callback that renders a percentage bar to the terminal."""
    out = stream or sys.stderr
    is_tty = hasattr(out, "isatty") and out.isatty()
    last_milestone = [-1]

    def _callback(done: int, total: int, label: str = "") -> None:
        if total <= 0:
            return
        pct = min(100, int(done * 100 / total))
        bar_len = 24
        filled = int(bar_len * done / total)
        bar = "#" * filled + "-" * (bar_len - filled)
        msg = f"{prefix} [{bar}] {pct:3d}% ({done}/{total}) {label:<12}"
        if is_tty:
            end = "\n" if done >= total else "\r"
            out.write(msg + end)
            out.flush()
        else:
            milestone = (pct // 25) * 25
            if done == 1 or done >= total or milestone > last_milestone[0]:
                last_milestone[0] = milestone
                out.write(msg.rstrip() + "\n")
                out.flush()

    return _callback


def classify_missing_today_bars(stats: Dict[str, Any], saw_today: bool) -> str:
    """Classify why today's bars were absent: 'ok', 'holiday', or 'error'."""
    if saw_today:
        return "ok"
    successes = int(stats.get("fetch_successes", 0))
    errors = int(stats.get("fetch_errors", 0))
    if successes > 0 and errors <= successes:
        return "holiday"
    return "error"


def run_scan_once(
    provider: MarketDataProvider,
    symbols: List[str],
    timeframes: List[str],
    cfg: Dict[str, Any] = CONFIG,
    refresh_cache: bool = False,
    closed_only: bool = False,
    volume_mode: bool = False,
    asof: Optional[dt.datetime] = None,
    prev_passing: Optional[Set[Tuple[str, str]]] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    stats_out: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, List[RuleEval]], List[str], Dict[str, List[str]], Dict[str, str], bool]:
    """Execute one scan pass across all symbols and timeframes."""
    eval_now = asof or now_et()
    results_by_tf: Dict[str, List[RuleEval]] = {tf: [] for tf in timeframes}
    illiquid: Dict[str, str] = {}
    no_data_symbols: List[str] = []
    skipped_short: Dict[str, List[str]] = {tf: [] for tf in timeframes}
    invalid_symbols: Dict[str, str] = {}
    saw_today_bar = False
    today_date = eval_now.date()
    fetch_errors = 0
    fetch_successes = 0
    first_fetch_error: Optional[str] = None

    # Intraday before 1d so the daily rule can use same-time-of-day 15m relative volume.
    ordered_tfs = sorted(timeframes, key=lambda t: {"15m": 0, "1h": 1, "1d": 2, "1w": 3}.get(t, 9))
    liquidity_on = bool((cfg.get("liquidity") or {}).get("enabled", False)) and "1d" in timeframes
    intraday_cache_for_asof: Dict[str, pd.DataFrame] = {}
    intraday_15m_by_sym: Dict[str, pd.DataFrame] = {}

    provider.reset_scan_stats()
    try:
        provider.prefetch_scan(
            symbols,
            ordered_tfs,
            cfg["lookback_days"],
            refresh_cache=refresh_cache,
            asof=asof,
        )
    except Exception as exc:
        logger.warning("Provider batch prefetch failed (falling back to per-symbol fetch): %s", exc)

    total_syms = len(symbols)
    for idx_sym, sym in enumerate(symbols, start=1):
        sym_no_data_all = True
        if liquidity_on:
            try:
                daily_pre = provider.fetch_ohlcv(
                    sym, "1d", lookback_days=int(cfg["lookback_days"]["1d"]), refresh_cache=refresh_cache, asof=asof
                )
            except Exception:
                daily_pre = None
            if daily_pre is not None and not daily_pre.empty:
                liq_ok, liq_detail = check_liquidity(drop_open_bar(daily_pre, "1d", now=eval_now, cfg=cfg), cfg)
                if not liq_ok:
                    illiquid[sym] = liq_detail
                    if progress_callback is not None:
                        progress_callback(idx_sym, total_syms, sym)
                    continue
        for tf in ordered_tfs:
            lookback = int(cfg["lookback_days"][tf])
            try:
                df = provider.fetch_ohlcv(
                    sym,
                    tf,
                    lookback_days=lookback,
                    refresh_cache=refresh_cache and not (tf == "1d" and liquidity_on),
                    asof=asof,
                )
                fetch_successes += 1
            except Exception as exc:
                fetch_errors += 1
                if first_fetch_error is None:
                    first_fetch_error = f"{sym} [{tf}]: {exc}"
                logger.warning("Fetch failed for %s [%s]: %s", sym, tf, exc)
                invalid_symbols[f"{sym}:{tf}"] = f"fetch error: {exc}"
                continue

            if df is None or df.empty:
                continue

            sym_no_data_all = False
            if tf == "15m":
                intraday_15m_by_sym[sym] = df
                intraday_cache_for_asof[sym] = df
            elif tf == "1h":
                intraday_cache_for_asof[sym] = df

            if asof is not None and tf == "1d" and sym in intraday_cache_for_asof:
                open_dt, close_dt = session_bounds(to_et(asof).date())
                if is_trading_day(to_et(asof).date()) and open_dt <= to_et(asof) < close_dt:
                    df = reconstruct_daily_asof(df, intraday_cache_for_asof[sym], asof)

            if df.index[-1].date() == today_date:
                saw_today_bar = True

            ok, reason = validate_candles(
                df,
                tf,
                check_intra_session_gaps=True,
                recent_bars_for_gap_check=int(cfg["min_bars"]),
            )
            if not ok:
                logger.warning("Skipping %s [%s] due to irregular candles: %s", sym, tf, reason)
                invalid_symbols[f"{sym}:{tf}"] = reason
                continue

            ev = evaluate_latest_bar(
                df,
                symbol=sym,
                timeframe=tf,
                cfg=cfg,
                closed_only=closed_only,
                now=eval_now,
                require_volume=volume_mode,
                intraday_15m_df=intraday_15m_by_sym.get(sym),
            )
            if ev is None:
                skipped_short[tf].append(sym)
                continue

            if ev.passed_required:
                key = (tf, sym)
                if prev_passing is None or key not in prev_passing:
                    ev.is_new = True
            results_by_tf[tf].append(ev)

        if sym_no_data_all:
            no_data_symbols.append(sym)
        if progress_callback is not None:
            progress_callback(idx_sym, total_syms, sym)

    if stats_out is not None:
        p_stats = provider.get_scan_stats()
        stats_out.clear()
        stats_out.update(
            {
                "fetch_successes": fetch_successes,
                "fetch_errors": fetch_errors,
                "first_fetch_error": first_fetch_error,
                "rest_calls": int(p_stats.get("rest_calls", 0)),
                "throttle_events": int(p_stats.get("throttle_events", 0)),
                "illiquid": dict(illiquid),
            }
        )
    if illiquid:
        logger.info("Liquidity gate skipped %d symbol(s): %s", len(illiquid), ", ".join(sorted(illiquid)[:20]))

    return results_by_tf, no_data_symbols, skipped_short, invalid_symbols, saw_today_bar


def run_asof_validation(
    provider: MarketDataProvider,
    symbols: List[str],
    timeframes: List[str],
    asof: dt.datetime,
    cfg: Dict[str, Any] = CONFIG,
    closed_only: bool = False,
    volume_mode: bool = False,
    refresh_cache: bool = False,
) -> str:
    """Replay scan at ``asof`` and print per-rule pass/fail breakdown for each symbol & timeframe."""
    results_by_tf, no_data, skipped_short, invalid_syms, _ = run_scan_once(
        provider,
        symbols=symbols,
        timeframes=timeframes,
        cfg=cfg,
        refresh_cache=refresh_cache,
        closed_only=closed_only,
        volume_mode=volume_mode,
        asof=asof,
    )
    lines: List[str] = [
        f"\n=== Replay Validation as of {asof.strftime('%Y-%m-%d %H:%M %Z')} "
        f"({'CLOSED-ONLY' if closed_only else 'LIVE-FORMING'}) ==="
    ]
    for sym in symbols:
        lines.append(f"\n[{sym}]")
        for tf in timeframes:
            match = next((e for e in results_by_tf.get(tf, []) if e.symbol == sym), None)
            if match is None:
                reason = invalid_syms.get(f"{sym}:{tf}", "insufficient/no data")
                lines.append(f"  {tf:<3}: SKIPPED ({reason})")
                continue
            status = "PASS" if match.passed_required else f"FAIL ({', '.join(match.failed_rules)})"
            lines.append(
                f"  {tf:<3} bar={match.timestamp.strftime('%Y-%m-%d %H:%M')} "
                f"close={match.close:.2f} -> {status} | Score={match.quality_score}/3 "
                f"Bonuses={_format_bonuses(match)}"
            )
            for rname, detail in match.rule_details.items():
                lines.append(f"      - {rname:<16}: {detail}")
    if no_data:
        lines.append(f"\nNo data: {', '.join(no_data)}")
    if any(skipped_short.values()):
        lines.append(f"\nShort history: {skipped_short}")
    return "\n".join(lines)


def _bootstrap_mean_ci95(
    values: Sequence[float],
    n_boot: int = 800,
    seed: int = 42,
) -> Tuple[float, float]:
    """Return 95% percentile bootstrap confidence interval for the sample mean."""
    arr = np.asarray(values, dtype=float)
    arr = arr[np.isfinite(arr)]
    if len(arr) == 0:
        return 0.0, 0.0
    if len(arr) == 1:
        v = float(arr[0])
        return v, v
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(arr), size=(n_boot, len(arr)))
    means = arr[idx].mean(axis=1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return float(lo), float(hi)


def _summarize_returns(records: List[Dict[str, Any]], horizons: Sequence[int]) -> Dict[str, Any]:
    if not records:
        return {"count": 0, "low_sample_warning": True}
    df = pd.DataFrame(records)
    summary: Dict[str, Any] = {
        "count": len(df),
        "low_sample_warning": bool(len(df) < 30),
    }
    for h in horizons:
        col = f"ret_{h}"
        vals = df[col].dropna()
        summary[f"hit_{h}"] = float((vals > 0).mean() * 100.0) if len(vals) else 0.0
        summary[f"avg_{h}"] = float(vals.mean()) if len(vals) else 0.0
        summary[f"med_{h}"] = float(vals.median()) if len(vals) else 0.0
        lo, hi = _bootstrap_mean_ci95(vals.to_numpy(dtype=float))
        summary[f"ci95_{h}_lo"] = lo
        summary[f"ci95_{h}_hi"] = hi
        if f"excess_{h}" in df.columns:
            ex = df[f"excess_{h}"].dropna()
            if len(ex) > 0:
                summary[f"excess_avg_{h}"] = float(ex.mean())
                summary[f"bench_avg_{h}"] = float(df[f"bench_{h}"].dropna().mean()) if f"bench_{h}" in df.columns else 0.0
        if f"ret_excl_gap_{h}" in df.columns:
            eg = df[f"ret_excl_gap_{h}"].dropna()
            if len(eg) > 0:
                summary[f"excl_gap_avg_{h}"] = float(eg.mean())
    mdd = df["max_dd_10"].dropna()
    summary["avg_mdd_10"] = float(mdd.mean()) if len(mdd) else 0.0
    summary["med_mdd_10"] = float(mdd.median()) if len(mdd) else 0.0
    return summary


def _compute_forward_frame(
    df_ind: pd.DataFrame,
    timeframe: str,
    horizons: Sequence[int],
    entry_mode: str = "next_open",
    cost_bps: float = 0.0,
) -> pd.DataFrame:
    """Compute forward returns, max drawdown, and intraday gap-excluded returns for each bar."""
    max_h = max(horizons)
    cost_pct = float(cost_bps) / 100.0
    fwd = pd.DataFrame(index=df_ind.index)
    c = df_ind["close"].astype(float)
    o = df_ind["open"].astype(float)
    entry_px = o.shift(-1) if entry_mode == "next_open" else c

    # Intraday-only cumulative factor excluding overnight gaps across date boundaries
    dates = pd.Series(df_ind.index.date, index=df_ind.index)
    same_day = dates.eq(dates.shift(1)).fillna(False)
    prev_c = c.shift(1)
    with np.errstate(divide="ignore", invalid="ignore"):
        step_factor = np.where(same_day, c / prev_c, c / o)
    step_factor = np.where(np.isfinite(step_factor) & (step_factor > 0), step_factor, 1.0)
    cum_intraday = pd.Series(np.cumprod(step_factor), index=df_ind.index)

    # When entry_mode == "next_open", step i+1 starts intraday from open[i+1] if overnight gap crossed;
    # cum_intraday[i+1] / cum_intraday[i] ALREADY uses close[i+1]/open[i+1] on day change, and close[i+1]/close[i] same day.
    for h in horizons:
        fwd[f"ret_{h}"] = ((c.shift(-h) - entry_px) / entry_px * 100.0) - cost_pct
        if timeframe in ("15m", "1h"):
            fwd[f"ret_excl_gap_{h}"] = ((cum_intraday.shift(-h) / cum_intraday - 1.0) * 100.0) - cost_pct

    fut_min_low = pd.concat([df_ind["low"].shift(-k) for k in range(1, max_h + 1)], axis=1).min(axis=1)
    fwd["max_dd_10"] = np.minimum(0.0, (fut_min_low - entry_px) / entry_px * 100.0)
    return fwd


def _load_benchmark(
    provider: MarketDataProvider,
    timeframe: str,
    lookback_days: int,
    horizons: Sequence[int],
    entry_mode: str,
    cfg: Dict[str, Any],
    refresh_cache: bool = False,
) -> Optional[pd.DataFrame]:
    """Fetch benchmark (default SPY) candles if available; return forward return table or None."""
    bench_sym = str(cfg.get("backtest", {}).get("benchmark_symbol", "SPY"))
    df_n: Optional[pd.DataFrame] = None
    try:
        df_n = provider.fetch_ohlcv(bench_sym, timeframe, lookback_days=lookback_days, refresh_cache=refresh_cache)
    except Exception:
        df_n = None
    if df_n is None or df_n.empty:
        return None
    return _compute_forward_frame(df_n, timeframe, horizons=horizons, entry_mode=entry_mode, cost_bps=0.0)


def _prepare_backtest_frames(
    provider: MarketDataProvider,
    symbols: List[str],
    timeframes: Sequence[str],
    cfg: Dict[str, Any],
    max_h: int,
    refresh_cache: bool = False,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    entry_mode: Optional[str] = None,
    cost_bps: Optional[float] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and compute indicators + forward returns once per (tf, symbol)."""
    bt_cfg = cfg.get("backtest", {})
    eff_entry = entry_mode or str(bt_cfg.get("entry_mode", "next_open"))
    eff_cost = float(bt_cfg.get("cost_bps", 10.0) if cost_bps is None else cost_bps)
    horizons = (1, 3, 5, 10)

    frames_by_tf: Dict[str, Dict[str, pd.DataFrame]] = {}
    fwd_by_tf: Dict[str, Dict[str, pd.DataFrame]] = {}
    bench_by_tf: Dict[str, Optional[pd.DataFrame]] = {}
    tfs = [tf for tf in timeframes if tf in ("1w", "1d", "1h", "15m")]
    total_steps = max(1, len(tfs) * len(symbols))
    done_steps = 0

    for tf in tfs:
        lookback = int(cfg["backtest_lookback_days"].get(tf, cfg["lookback_days"][tf]))
        bench_by_tf[tf] = _load_benchmark(
            provider, tf, lookback, horizons=horizons, entry_mode=eff_entry, cfg=cfg, refresh_cache=refresh_cache
        )
        tf_data: Dict[str, pd.DataFrame] = {}
        tf_fwd: Dict[str, pd.DataFrame] = {}
        bt_min_bars = int(cfg.get("min_weekly_bars", 40)) if tf == "1w" else int(cfg["min_bars"])
        for sym in symbols:
            done_steps += 1
            try:
                df = provider.fetch_ohlcv(sym, tf, lookback_days=lookback, refresh_cache=refresh_cache)
            except Exception as exc:
                logger.warning("Backtest fetch failed for %s [%s]: %s", sym, tf, exc)
                if progress_callback is not None:
                    progress_callback(done_steps, total_steps, f"{sym} {tf}")
                continue
            if df is None or len(df) < bt_min_bars + max_h + 5:
                if progress_callback is not None:
                    progress_callback(done_steps, total_steps, f"{sym} {tf}")
                continue
            ok, reason = validate_candles(df, tf, check_intra_session_gaps=False)
            if not ok:
                logger.warning("Backtest skipping %s [%s]: %s", sym, tf, reason)
                if progress_callback is not None:
                    progress_callback(done_steps, total_steps, f"{sym} {tf}")
                continue

            df_ind = compute_indicators(df, cfg)
            tf_data[sym] = df_ind
            tf_fwd[sym] = _compute_forward_frame(
                df_ind,
                tf,
                horizons=horizons,
                entry_mode=eff_entry,
                cost_bps=eff_cost,
            )
            if progress_callback is not None:
                progress_callback(done_steps, total_steps, f"{sym} {tf}")

        frames_by_tf[tf] = tf_data
        fwd_by_tf[tf] = tf_fwd

    return {
        "ind": frames_by_tf,
        "fwd": fwd_by_tf,
        "bench": bench_by_tf,
        "meta": {"entry_mode": eff_entry, "cost_bps": eff_cost},
    }


def _candidate_bar_indices(
    df_ind: pd.DataFrame,
    timeframe: str,
    cfg: Dict[str, Any],
    min_idx: int,
    max_idx_excl: int,
) -> np.ndarray:
    """Vectorized necessary-condition prefilter to skip obvious non-breakout bars fast."""
    tf_cfg = cfg["timeframes"][timeframe]
    n_rise = int(tf_cfg["ema_rising_lookback"])
    max_ext = float(tf_cfg["max_ext_ema21_pct"])
    strong_min = float(cfg["strong_close_min"])

    c = df_ind["close"].to_numpy(dtype=float)
    h = df_ind["high"].to_numpy(dtype=float)
    l = df_ind["low"].to_numpy(dtype=float)
    e9 = df_ind["ema9"].to_numpy(dtype=float)
    e21 = df_ind["ema21"].to_numpy(dtype=float)
    e50 = df_ind["ema50"].to_numpy(dtype=float)
    e200 = df_ind["ema200"].to_numpy(dtype=float)

    n = len(c)
    if max_idx_excl <= min_idx:
        return np.empty(0, dtype=int)

    mask = np.zeros(n, dtype=bool)
    sl = slice(min_idx, max_idx_excl)
    if tf_cfg["trend_mode"] == "ema_stack":
        trend_ok = (e9[sl] > e21[sl]) & (e21[sl] > e50[sl]) & (e50[sl] > e200[sl])
    else:
        trend_ok = (c[sl] > e50[sl]) & (e50[sl] > e200[sl])

    rise_ok = (e21[sl] > e21[min_idx - n_rise : max_idx_excl - n_rise]) & (
        e50[sl] > e50[min_idx - n_rise : max_idx_excl - n_rise]
    )
    ext_ok = ((c[sl] - e21[sl]) / np.where(e21[sl] > 0, e21[sl], np.nan) * 100.0) <= max_ext
    rng = h[sl] - l[sl]
    with np.errstate(divide="ignore", invalid="ignore"):
        strong_ok = np.where(rng > 0, (c[sl] - l[sl]) / rng >= strong_min, False)
    above_prev_h = c[sl] > h[min_idx - 1 : max_idx_excl - 1]

    mask[sl] = trend_ok & rise_ok & ext_ok & strong_ok & above_prev_h
    return np.flatnonzero(mask)


def _build_baseline_summary(
    sig_timestamps: Set[pd.Timestamp],
    fwd_by_sym: Dict[str, pd.DataFrame],
    horizons: Sequence[int],
) -> Dict[str, Any]:
    max_h = max(horizons)
    base_records: List[Dict[str, Any]] = []
    if sig_timestamps:
        sig_idx = pd.DatetimeIndex(sorted(sig_timestamps))
        for sym, fwd in fwd_by_sym.items():
            valid_ts = fwd.index.intersection(sig_idx)
            if len(valid_ts) == 0:
                continue
            sub = fwd.loc[valid_ts].dropna(subset=[f"ret_{max_h}", "max_dd_10"])
            for ts, row in sub.iterrows():
                rec = {"timestamp": ts, "symbol": sym, "max_dd_10": float(row["max_dd_10"])}
                for h in horizons:
                    rec[f"ret_{h}"] = float(row[f"ret_{h}"])
                base_records.append(rec)
    return _summarize_returns(base_records, horizons)


def _evaluate_backtest_windows(
    prepared: Dict[str, Dict[str, pd.DataFrame]],
    timeframes_by_window: Dict[str, Sequence[str]],
    cfg: Dict[str, Any],
    horizons: Sequence[int],
    window_days_map: Dict[str, Optional[int]],
    reference_now: Optional[dt.datetime] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    progress_offset: int = 0,
    progress_total: int = 1,
) -> Dict[str, Dict[str, Any]]:
    """Evaluate all requested windows (e.g. full + 60d) in a single pass per (tf, symbol)."""
    max_h = max(horizons)
    ref = reference_now or now_et()
    cutoffs: Dict[str, Optional[pd.Timestamp]] = {
        w_key: (pd.Timestamp(ref - dt.timedelta(days=int(days))) if days is not None else None)
        for w_key, days in window_days_map.items()
    }

    all_tfs = list(dict.fromkeys(tf for tfs in timeframes_by_window.values() for tf in tfs))
    eval_steps_total = sum(len(prepared["ind"].get(tf, {})) for tf in all_tfs)
    eval_done = 0

    dedup_cfg = cfg.get("backtest", {}).get("dedup_bars", {"1d": 5, "1h": 8, "15m": 12})
    bench_by_tf = prepared.get("bench", {})

    # Collect signal records once per timeframe across all bars, with per-symbol dedup windows, then slice per window.
    raw_signals: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for tf in all_tfs:
        tf_data = prepared["ind"].get(tf, {})
        fwd_by_sym = prepared["fwd"].get(tf, {})
        bench_fwd = bench_by_tf.get(tf)
        dedup_n = int(dedup_cfg.get(tf, 0))
        with_recs: List[Dict[str, Any]] = []
        without_recs: List[Dict[str, Any]] = []

        for sym, df_ind in tf_data.items():
            eval_done += 1
            n = len(df_ind)
            min_idx = int(cfg["min_bars"]) - 1
            max_idx_excl = n - max_h
            fwd = fwd_by_sym[sym]

            last_sig_with = -10**9
            last_sig_without = -10**9
            cand_indices = _candidate_bar_indices(df_ind, tf, cfg, min_idx, max_idx_excl)
            for i in cand_indices:
                ev_no_coil = evaluate_bar_at(
                    df_ind,
                    int(i),
                    symbol=sym,
                    timeframe=tf,
                    cfg=cfg,
                    require_volume=False,
                    require_coil_override=False,
                )
                if ev_no_coil is None or not ev_no_coil.passed_required:
                    continue

                ts = df_ind.index[int(i)]
                f_row = fwd.iloc[int(i)]
                rec: Dict[str, Any] = {
                    "timestamp": ts,
                    "symbol": sym,
                    "max_dd_10": float(f_row["max_dd_10"]),
                }
                for h in horizons:
                    rec[f"ret_{h}"] = float(f_row[f"ret_{h}"])
                    eg_col = f"ret_excl_gap_{h}"
                    if eg_col in fwd.columns and pd.notna(f_row.get(eg_col)):
                        rec[eg_col] = float(f_row[eg_col])
                    if bench_fwd is not None and ts in bench_fwd.index and pd.notna(bench_fwd.loc[ts, f"ret_{h}"]):
                        n_ret = float(bench_fwd.loc[ts, f"ret_{h}"])
                        rec[f"bench_{h}"] = n_ret
                        rec[f"excess_{h}"] = float(rec[f"ret_{h}"] - n_ret)

                if int(i) - last_sig_without >= dedup_n:
                    without_recs.append(rec)
                    last_sig_without = int(i)

                coil_ok = (
                    ev_no_coil.rule_details.get("coil_range", "").startswith("PASS")
                    and ev_no_coil.rule_details.get("coil_contraction", "").startswith("PASS")
                )
                if coil_ok and (int(i) - last_sig_with >= dedup_n):
                    with_recs.append(rec)
                    last_sig_with = int(i)

            if progress_callback is not None:
                cur_step = progress_offset + int(eval_done * max(1, progress_total - progress_offset) / max(1, eval_steps_total))
                progress_callback(min(progress_total, cur_step), progress_total, f"eval {sym} {tf}")

        raw_signals[tf] = {"With Coil Rules": with_recs, "Without Coil Rules": without_recs}

    out: Dict[str, Dict[str, Any]] = {}
    for w_key, w_tfs in timeframes_by_window.items():
        cutoff = cutoffs[w_key]
        tf_results: Dict[str, Any] = {}
        for tf in w_tfs:
            tf_data = prepared["ind"].get(tf, {})
            fwd_by_sym = prepared["fwd"].get(tf, {})
            if not tf_data:
                tf_results[tf] = {"symbols": 0, "variants": {}}
                continue

            variant_summaries: Dict[str, Dict[str, Any]] = {}
            for label in ("With Coil Rules", "Without Coil Rules"):
                recs = raw_signals[tf][label]
                if cutoff is not None:
                    recs = [r for r in recs if r["timestamp"] >= cutoff]
                sig_ts = {r["timestamp"] for r in recs}
                variant_summaries[label] = {
                    "signal": _summarize_returns(recs, horizons),
                    "baseline": _build_baseline_summary(sig_ts, fwd_by_sym, horizons),
                }
            tf_results[tf] = {"symbols": len(tf_data), "variants": variant_summaries}
        out[w_key] = {"window_days": window_days_map[w_key], "timeframes": tf_results}

    return out


def _evaluate_backtest_window(
    prepared: Dict[str, Dict[str, pd.DataFrame]],
    timeframes: Sequence[str],
    cfg: Dict[str, Any],
    horizons: Sequence[int],
    window_days: Optional[int] = None,
    reference_now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Evaluate precomputed indicator frames over all bars or only the last ``window_days`` days."""
    res = _evaluate_backtest_windows(
        prepared,
        timeframes_by_window={"single": timeframes},
        cfg=cfg,
        horizons=horizons,
        window_days_map={"single": window_days},
        reference_now=reference_now,
    )
    return res["single"]


def _format_backtest_section(
    title: str,
    bt_data: Dict[str, Any],
    horizons: Sequence[int],
    meta: Optional[Dict[str, Any]] = None,
) -> List[str]:
    lines: List[str] = [f"\n=== {title} ==="]
    if meta:
        lines.append(
            f"Assumptions: entry={meta.get('entry_mode', 'next_open')} | cost={meta.get('cost_bps', 10.0):.1f} bps | "
            f"universe={meta.get('universe_note', 'current symbols (survivorship bias applies — use --historical-symbols for past constituents)')}"
        )
    has_bench = False
    for tf, info in bt_data["timeframes"].items():
        if info["symbols"] == 0:
            lines.append(f"\n[{tf}] Insufficient valid data for backtest.")
            continue
        lines.append(f"\n--- Timeframe: {tf} ({info['symbols']} symbols evaluated) ---")
        variant_summaries = info["variants"]
        for label in ("With Coil Rules", "Without Coil Rules"):
            s = variant_summaries[label]["signal"]
            b = variant_summaries[label]["baseline"]
            warn_str = " [WARNING: N < 30 low sample]" if s.get("low_sample_warning") and s["count"] > 0 else ""
            lines.append(f"  {label}: signals={s['count']}{warn_str}")
            if s["count"] == 0:
                lines.append("    No signals fired.")
                continue
            for h in horizons:
                ci_lo = s.get(f"ci95_{h}_lo", s[f"avg_{h}"])
                ci_hi = s.get(f"ci95_{h}_hi", s[f"avg_{h}"])
                extra_parts: List[str] = []
                if f"excess_avg_{h}" in s:
                    has_bench = True
                    extra_parts.append(f"vsSPY={s[f'excess_avg_{h}']:+.2f}%")
                if f"excl_gap_avg_{h}" in s:
                    extra_parts.append(f"ExclGap={s[f'excl_gap_avg_{h}']:+.2f}%")
                extra = f" | {' '.join(extra_parts)}" if extra_parts else ""
                lines.append(
                    f"    +{h:>2d}b | Signal: hit={s[f'hit_{h}']:5.1f}% avg={s[f'avg_{h}']:+6.2f}% "
                    f"(CI95=[{ci_lo:+.2f}%,{ci_hi:+.2f}%]) med={s[f'med_{h}']:+6.2f}% "
                    f"|| Baseline ({b['count']}): hit={b[f'hit_{h}']:5.1f}% avg={b[f'avg_{h}']:+6.2f}% med={b[f'med_{h}']:+6.2f}%{extra}"
                )
            lines.append(
                f"    10b MaxDD | Signal avg={s['avg_mdd_10']:+6.2f}% med={s['med_mdd_10']:+6.2f}% "
                f"|| Baseline avg={b['avg_mdd_10']:+6.2f}% med={b['med_mdd_10']:+6.2f}%"
            )

        with_s = variant_summaries["With Coil Rules"]["signal"]
        no_s = variant_summaries["Without Coil Rules"]["signal"]
        if with_s["count"] > 0 and no_s["count"] > 0:
            diff_avg5 = with_s["avg_5"] - no_s["avg_5"]
            diff_hit5 = with_s["hit_5"] - no_s["hit_5"]
            diff_mdd = with_s["avg_mdd_10"] - no_s["avg_mdd_10"]
            verdict = "IMPROVED" if (diff_avg5 > 0 and diff_hit5 >= 0) else "MIXED/DID NOT IMPROVE"
            lines.append(
                f"  Coil Rule Impact (5-bar): {verdict} "
                f"(avg5 {diff_avg5:+.2f}%, hit5 {diff_hit5:+.1f}%, avg10b_MDD {diff_mdd:+.2f}%)"
            )
    if not has_bench:
        lines.append("  Benchmark: SPY unavailable — excess return skipped.")
    return lines


def run_backtest_suite(
    provider: MarketDataProvider,
    symbols: List[str],
    cfg: Dict[str, Any] = CONFIG,
    refresh_cache: bool = False,
    include_60d: bool = True,
    custom_window_days: Optional[int] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    entry_mode: Optional[str] = None,
    cost_bps: Optional[float] = None,
    universe_note: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Run full-history (1d, 1h) and 60-day (1d, 1h, 15m) backtests with shared data fetching."""
    horizons = (1, 3, 5, 10)
    max_h = max(horizons)
    fetch_tfs = ("1w", "1d", "1h", "15m") if (include_60d or custom_window_days is not None) else ("1w", "1d", "1h")
    fetch_total = max(1, len(fetch_tfs) * len(symbols))
    overall_total = max(1, int(fetch_total * 1.45))  # ~70% fetch/prep, ~30% rule evaluation

    def _fetch_cb(done: int, total: int, label: str) -> None:
        if progress_callback is not None:
            progress_callback(done, overall_total, f"load {label}")

    prepared = _prepare_backtest_frames(
        provider,
        symbols=symbols,
        timeframes=fetch_tfs,
        cfg=cfg,
        max_h=max_h,
        refresh_cache=refresh_cache,
        progress_callback=_fetch_cb if progress_callback is not None else None,
        entry_mode=entry_mode,
        cost_bps=cost_bps,
    )
    meta = dict(prepared.get("meta", {}))
    if universe_note:
        meta["universe_note"] = universe_note

    lines: List[str] = [
        "WARNING: Backtesting on today's index constituents introduces survivorship bias; "
        "pass --historical-symbols <file> with past constituents when testing historical edges."
    ] if not universe_note else []
    structured: Dict[str, Any] = {"meta": meta}

    if custom_window_days is not None:
        evaluated = _evaluate_backtest_windows(
            prepared,
            timeframes_by_window={"custom": ("1d", "1h", "15m")},
            cfg=cfg,
            horizons=horizons,
            window_days_map={"custom": custom_window_days},
            progress_callback=progress_callback,
            progress_offset=fetch_total,
            progress_total=overall_total,
        )
        custom_data = evaluated["custom"]
        structured["custom"] = custom_data
        lines.extend(
            _format_backtest_section(
                f"Momentum-Breakout Backtest — Last {custom_window_days} Days (Zero Look-Ahead)",
                custom_data,
                horizons,
                meta=meta,
            )
        )
        return "\n".join(lines), structured

    tf_windows: Dict[str, Sequence[str]] = {"full": ("1w", "1d", "1h")}
    day_windows: Dict[str, Optional[int]] = {"full": None}
    if include_60d:
        days_60 = int(cfg.get("backtest_60d_window_days", 60))
        tf_windows["60d"] = ("1d", "1h", "15m")
        day_windows["60d"] = days_60

    evaluated = _evaluate_backtest_windows(
        prepared,
        timeframes_by_window=tf_windows,
        cfg=cfg,
        horizons=horizons,
        window_days_map=day_windows,
        progress_callback=progress_callback,
        progress_offset=fetch_total,
        progress_total=overall_total,
    )

    full_data = evaluated["full"]
    structured["full"] = full_data
    lines.extend(
        _format_backtest_section(
            "Momentum-Breakout Backtest — Full History (Zero Look-Ahead)",
            full_data,
            horizons,
            meta=meta,
        )
    )

    if include_60d:
        days_60 = int(cfg.get("backtest_60d_window_days", 60))
        d60_data = evaluated["60d"]
        structured["60d"] = d60_data
        lines.extend(
            _format_backtest_section(
                f"Momentum-Breakout Backtest — Last {days_60} Days Report (Zero Look-Ahead)",
                d60_data,
                horizons,
                meta=meta,
            )
        )

    return "\n".join(lines), structured


def run_backtest(
    provider: MarketDataProvider,
    symbols: List[str],
    cfg: Dict[str, Any] = CONFIG,
    refresh_cache: bool = False,
    timeframes: Sequence[str] = ("1d", "1h"),
    horizons: Sequence[int] = (1, 3, 5, 10),
    window_days: Optional[int] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    entry_mode: Optional[str] = None,
    cost_bps: Optional[float] = None,
) -> str:
    """Backtest rules with and without coil rules, comparing against same-date baseline."""
    max_h = max(horizons)
    prepared = _prepare_backtest_frames(
        provider,
        symbols=symbols,
        timeframes=timeframes,
        cfg=cfg,
        max_h=max_h,
        refresh_cache=refresh_cache,
        progress_callback=progress_callback,
        entry_mode=entry_mode,
        cost_bps=cost_bps,
    )
    data = _evaluate_backtest_window(
        prepared,
        timeframes=timeframes,
        cfg=cfg,
        horizons=horizons,
        window_days=window_days,
    )
    title = (
        f"Momentum-Breakout Backtest — Last {window_days} Days (Zero Look-Ahead)"
        if window_days is not None
        else "Momentum-Breakout Backtest (Zero Look-Ahead)"
    )
    return "\n".join(_format_backtest_section(title, data, horizons, meta=prepared.get("meta")))


SWEEP_GRID: Dict[str, Any] = {
    "contraction_ratios": (0.70, 0.80, 0.90, 1.05),
    "coil_widths_by_tf": {
        "1h": (2.0, 2.5, 3.0, 3.5),
        "15m": (1.0, 1.25, 1.5),
    },
}


def run_parameter_sweep(
    provider: MarketDataProvider,
    symbols: List[str],
    cfg: Dict[str, Any] = CONFIG,
    refresh_cache: bool = False,
    timeframes: Sequence[str] = ("1h", "15m"),
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Sweep contraction_ratio and coil_max_range_pct with first-half / second-half OOS validation."""
    import copy

    horizons = (5,)
    max_h = 5
    sweep_tfs = [tf for tf in timeframes if tf in SWEEP_GRID["coil_widths_by_tf"]]
    if not sweep_tfs:
        sweep_tfs = ["1h", "15m"]

    loose_cfg = copy.deepcopy(cfg)
    loose_cfg["contraction_ratio_max"] = max(SWEEP_GRID["contraction_ratios"])
    for tf in sweep_tfs:
        loose_cfg["timeframes"][tf]["coil_max_range_pct"] = max(SWEEP_GRID["coil_widths_by_tf"][tf])

    prepared = _prepare_backtest_frames(
        provider,
        symbols=symbols,
        timeframes=sweep_tfs,
        cfg=loose_cfg,
        max_h=max_h,
        refresh_cache=refresh_cache,
        progress_callback=progress_callback,
    )

    lines: List[str] = [
        "\n=== Tight-Coil Parameter Sweep (First-Half vs Second-Half Split) ===",
        "Note: Pick candidates on First-Half (H1) and verify stability on Second-Half (H2) before changing CONFIG.",
    ]
    structured: Dict[str, Any] = {}

    for tf in sweep_tfs:
        tf_data = prepared["ind"].get(tf, {})
        fwd_by_sym = prepared["fwd"].get(tf, {})
        if not tf_data:
            lines.append(f"\n[{tf}] Insufficient valid data for sweep.")
            structured[tf] = []
            continue

        all_ts = sorted({ts for df_ind in tf_data.values() for ts in df_ind.index})
        mid_ts = all_ts[len(all_ts) // 2] if all_ts else None

        base_records: List[Dict[str, Any]] = []
        min_idx = int(loose_cfg["min_bars"]) - 1
        for sym, df_ind in tf_data.items():
            max_idx_excl = len(df_ind) - max_h
            fwd = fwd_by_sym[sym]
            cand_indices = _candidate_bar_indices(df_ind, tf, loose_cfg, min_idx, max_idx_excl)
            for i in cand_indices:
                ev = evaluate_bar_at(
                    df_ind,
                    int(i),
                    symbol=sym,
                    timeframe=tf,
                    cfg=loose_cfg,
                    require_volume=False,
                    require_coil_override=True,
                )
                if ev is None or not ev.passed_required:
                    continue
                ret5 = fwd["ret_5"].iloc[int(i)]
                if pd.isna(ret5):
                    continue
                base_records.append(
                    {
                        "ts": df_ind.index[int(i)],
                        "symbol": sym,
                        "coil_w": ev.coil_width_pct,
                        "contr": ev.contraction_ratio,
                        "ret_5": float(ret5),
                    }
                )

        rows_out: List[Dict[str, Any]] = []
        lines.append(f"\n--- Sweep Timeframe: {tf} ({len(tf_data)} symbols | split={mid_ts.strftime('%Y-%m-%d') if mid_ts is not None else 'N/A'}) ---")
        header = f"{'ContrMax':>8} {'CoilW%':>7} | {'H1_N':>5} {'H1_Hit%':>7} {'H1_Avg5':>8} | {'H2_N':>5} {'H2_Hit%':>7} {'H2_Avg5':>8} | {'All_N':>5} {'All_Avg5':>8}"
        lines.append(header)
        lines.append("-" * len(header))

        for c_max in SWEEP_GRID["contraction_ratios"]:
            for w_max in SWEEP_GRID["coil_widths_by_tf"][tf]:
                matched = [r for r in base_records if r["contr"] < c_max and r["coil_w"] <= w_max]
                h1 = [r["ret_5"] for r in matched if mid_ts is None or r["ts"] < mid_ts]
                h2 = [r["ret_5"] for r in matched if mid_ts is not None and r["ts"] >= mid_ts]
                all_r = [r["ret_5"] for r in matched]

                def _stats(vals: List[float]) -> Tuple[int, float, float]:
                    if not vals:
                        return 0, 0.0, 0.0
                    arr = np.asarray(vals, dtype=float)
                    return len(vals), float((arr > 0).mean() * 100.0), float(arr.mean())

                h1_n, h1_hit, h1_avg = _stats(h1)
                h2_n, h2_hit, h2_avg = _stats(h2)
                all_n, _, all_avg = _stats(all_r)
                rec_row = {
                    "contraction_ratio_max": c_max,
                    "coil_max_range_pct": w_max,
                    "h1_count": h1_n,
                    "h1_hit_5": h1_hit,
                    "h1_avg_5": h1_avg,
                    "h2_count": h2_n,
                    "h2_hit_5": h2_hit,
                    "h2_avg_5": h2_avg,
                    "all_count": all_n,
                    "all_avg_5": all_avg,
                }
                rows_out.append(rec_row)
                lines.append(
                    f"{c_max:>8.2f} {w_max:>6.2f}% | {h1_n:>5d} {h1_hit:>6.1f}% {h1_avg:>+7.2f}% | "
                    f"{h2_n:>5d} {h2_hit:>6.1f}% {h2_avg:>+7.2f}% | {all_n:>5d} {all_avg:>+7.2f}%"
                )

        structured[tf] = rows_out

    return "\n".join(lines), structured


def parse_asof(value: Optional[str]) -> Optional[dt.datetime]:
    if not value:
        return None
    parsed = dt.datetime.strptime(value.strip(), "%Y-%m-%d %H:%M")
    return parsed.replace(tzinfo=ET)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="US tight-coil momentum-breakout stock screener (NYSE/Nasdaq)")
    p.add_argument("--tf", default="1h,1d,1w", help="Comma-separated timeframes (default: 1h,1d,1w; 15m also available)")
    p.add_argument("--symbols", type=Path, default=None,
                   help="Path to a text file of US tickers (one per line; BRK.B or BRK-B both accepted)")
    uni = p.add_mutually_exclusive_group()
    uni.add_argument("--sp500", action="store_true", help="Scan the S&P 500 (refreshed daily, bundled fallback)")
    uni.add_argument("--nasdaq100", action="store_true", help="Scan the Nasdaq-100 (refreshed daily, bundled fallback)")
    uni.add_argument("--core", action="store_true", help="Scan S&P 500 + Nasdaq-100 combined (deduplicated)")
    uni.add_argument("--midsmall", action="store_true", help="Scan S&P MidCap 400 + SmallCap 600 (needs network)")
    uni.add_argument("--nyse", action="store_true",
                     help="Scan all NYSE-listed common stocks (Nasdaq Trader directory; pair with --min-price 10)")
    uni.add_argument("--nasdaq", action="store_true",
                     help="Scan all Nasdaq-listed common stocks (Nasdaq Trader directory; pair with --min-price 10)")
    p.add_argument("--refresh-universe", action="store_true",
                   help="Force re-download of the selected index constituents before scanning")
    p.add_argument("--interval", type=int, default=CONFIG["default_scan_interval_sec"],
                   help="Scan loop interval in seconds (default: 180)")
    p.add_argument("--once", action="store_true", help="Run a single scan and exit")
    p.add_argument("--closed-only", action="store_true", help="Drop in-progress bar and evaluate only closed bars")
    p.add_argument("--near", action="store_true", help="Also list near-miss stocks failing exactly 1 required rule")
    p.add_argument("--volume", action="store_true", help="Require latest bar volume > 1.5x 20-bar average")
    p.add_argument("--min-price", type=float, default=None,
                   help="Minimum last close for the liquidity gate (default: CONFIG liquidity min_price, $5)")
    p.add_argument("--no-liquidity", action="store_true",
                   help="Disable the min price / min average dollar-volume gate (see CONFIG['liquidity'])")
    p.add_argument("--always", action="store_true", help="Scan even outside regular US market hours")
    p.add_argument("--provider", choices=["yfinance", "alpaca"], default="yfinance",
                   help="Market data provider (default: yfinance; alpaca needs ALPACA_API_KEY_ID/SECRET)")
    p.add_argument("--feed", choices=["sip", "iex"], default=None,
                   help="Alpaca feed: sip (full market, 15-min delayed on free plan; default) or iex (real-time, IEX-only volume)")
    p.add_argument("--refresh-cache", action="store_true", help="Force re-download of cached historical data")
    p.add_argument("--backtest", action="store_true", help="Run historical backtest (full + 60-day report)")
    p.add_argument("--backtest-days", type=int, default=None,
                   help="Optional custom lookback evaluation window in days for --backtest (e.g. 60)")
    p.add_argument("--entry", choices=["next_open", "close"], default=CONFIG["backtest"]["entry_mode"],
                   help="Backtest entry timing: next_open (default) or close")
    p.add_argument("--cost-bps", type=float, default=CONFIG["backtest"]["cost_bps"],
                   help="Round-trip transaction cost in basis points deducted in --backtest (default: 5)")
    p.add_argument("--historical-symbols", type=Path, default=None,
                   help="Optional past-date constituent symbols file for --backtest to avoid survivorship bias")
    p.add_argument("--sweep", action="store_true",
                   help="Run parameter grid sweep (contraction_ratio & coil width) with first-half/second-half split")
    p.add_argument("--asof", type=str, default=None, help='Replay scan at a past US/Eastern time "YYYY-MM-DD HH:MM"')
    p.add_argument("--telegram", action="store_true", help="Send Telegram alerts on new signals")
    p.add_argument("--telegram-confirm", action="store_true",
                   help="Send Telegram follow-up when a previously forming signal confirms or fades on bar close")
    p.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return p


def _universe_file_is_fresh(path: Path) -> bool:
    return path.exists() and dt.datetime.fromtimestamp(path.stat().st_mtime, tz=ET).date() >= now_et().date()


def resolve_cli_universe(args: argparse.Namespace, cfg: Dict[str, Any] = CONFIG) -> List[str]:
    """Pick the scan universe from CLI flags (index flags, --symbols file, or DEFAULT_SYMBOLS)."""
    if args.symbols is not None:
        return load_symbols_file(args.symbols)

    def _load(index_key: str, fetcher: Callable[..., List[str]]) -> List[str]:
        path = Path(cfg[f"default_{index_key}_file"])
        if args.refresh_universe or not _universe_file_is_fresh(path):
            syms = fetcher(output_path=path)
            where = f" -> {path}" if _universe_file_is_fresh(path) else " (bundled/cached fallback)"
            print(f"Loaded {len(syms)} {index_key} symbols{where}")
            return syms
        return load_symbols_file(path)

    if args.sp500:
        return _load("sp500", fetch_sp500_symbols)
    if args.nasdaq100:
        return _load("nasdaq100", fetch_nasdaq100_symbols)
    if args.midsmall:
        return _load("midsmall", fetch_midsmall_symbols)
    if args.nyse:
        return _load("nyse", fetch_nyse_symbols)
    if args.nasdaq:
        return _load("nasdaq", fetch_nasdaq_symbols)
    if args.core:
        combined: List[str] = []
        for sym in _load("sp500", fetch_sp500_symbols) + _load("nasdaq100", fetch_nasdaq100_symbols):
            if sym not in combined:
                combined.append(sym)
        return combined
    return list(DEFAULT_SYMBOLS)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    setup_logging(args.verbose)

    timeframes = [t.strip().lower() for t in args.tf.split(",") if t.strip()]
    for tf in timeframes:
        if tf not in CONFIG["timeframes"]:
            print(f"Unsupported timeframe '{tf}'. Valid choices: 15m, 1h, 1d, 1w", file=sys.stderr)
            return 2

    if args.min_price is not None:
        CONFIG["liquidity"]["min_price"] = float(args.min_price)
    if args.no_liquidity:
        CONFIG["liquidity"]["enabled"] = False

    symbols = resolve_cli_universe(args, CONFIG)
    asof_dt = parse_asof(args.asof)
    provider = build_provider(args.provider, cfg=CONFIG, feed=args.feed)
    valid_symbols, _ = provider.prepare(symbols, refresh_cache=args.refresh_cache)
    if not valid_symbols:
        print("No valid symbols to scan.", file=sys.stderr)
        return 1

    try:
        if args.sweep:
            sweep_report, _ = run_parameter_sweep(
                provider,
                symbols=valid_symbols,
                cfg=CONFIG,
                refresh_cache=args.refresh_cache,
                timeframes=timeframes,
                progress_callback=make_cli_progress_bar("Sweep"),
            )
            print(sweep_report)
            return 0

        if args.backtest:
            bt_syms = valid_symbols
            universe_note: Optional[str] = None
            if args.historical_symbols is not None:
                raw_hist = load_symbols_file(args.historical_symbols)
                bt_syms, _ = provider.prepare(raw_hist, refresh_cache=args.refresh_cache)
                universe_note = f"past-date constituents from {args.historical_symbols}"
            report, _ = run_backtest_suite(
                provider,
                symbols=bt_syms,
                cfg=CONFIG,
                refresh_cache=args.refresh_cache,
                include_60d=True,
                custom_window_days=args.backtest_days,
                progress_callback=make_cli_progress_bar("Backtest"),
                entry_mode=args.entry,
                cost_bps=args.cost_bps,
                universe_note=universe_note,
            )
            print(report)
            return 0

        if asof_dt is not None:
            report = run_asof_validation(
                provider,
                symbols=valid_symbols,
                timeframes=timeframes,
                asof=asof_dt,
                cfg=CONFIG,
                closed_only=args.closed_only,
                volume_mode=args.volume,
                refresh_cache=args.refresh_cache,
            )
            print(report)
            return 0

        prev_passing: Optional[Set[Tuple[str, str]]] = None
        recorded_keys: Set[Tuple[str, str, str]] = set()
        log_path = Path(CONFIG["signals_log_csv"])
        holiday_checked_date: Optional[dt.date] = None

        while True:
            cur = now_et()
            if not args.once and not args.always and not is_market_open(cur, CONFIG):
                logger.info("Outside US market hours (%s ET). Waiting 60s...", cur.strftime("%a %H:%M:%S"))
                time.sleep(60)
                continue

            t0 = time.perf_counter()
            scan_stats: Dict[str, Any] = {}
            results_by_tf, no_data, skipped_short, invalid_syms, saw_today = run_scan_once(
                provider,
                symbols=valid_symbols,
                timeframes=timeframes,
                cfg=CONFIG,
                refresh_cache=args.refresh_cache if prev_passing is None else False,
                closed_only=args.closed_only,
                volume_mode=args.volume,
                prev_passing=prev_passing,
                progress_callback=make_cli_progress_bar("Scanning"),
                stats_out=scan_stats,
            )
            elapsed = time.perf_counter() - t0

            # Unscheduled-closure vs connectivity/auth check during market hours. Delayed feeds (Alpaca free SIP)
            # only have today's first bar ~15 minutes after the open, so wait until 10:00 ET.
            if (
                not args.once
                and not args.always
                and is_market_open(cur, CONFIG)
                and (cur.hour * 60 + cur.minute) >= (10 * 60)
                and not saw_today
            ):
                missing_kind = classify_missing_today_bars(scan_stats, saw_today)
                if missing_kind == "holiday":
                    if holiday_checked_date != cur.date():
                        logger.info("No bars received for %s during market hours; likely an unscheduled market closure.", cur.date())
                        holiday_checked_date = cur.date()
                    time.sleep(max(args.interval, 300))
                    continue
                else:
                    logger.error(
                        "Scan saw no today bars due to %d fetch errors (successes=%d, first_error=%s); retrying shortly.",
                        scan_stats.get("fetch_errors", 0),
                        scan_stats.get("fetch_successes", 0),
                        scan_stats.get("first_fetch_error") or "none",
                    )
                    time.sleep(min(args.interval, 30))
                    continue

            all_evals: List[RuleEval] = []
            passing_evals: List[RuleEval] = []
            current_passing: Set[Tuple[str, str]] = set()
            for tf in timeframes:
                for ev in results_by_tf.get(tf, []):
                    all_evals.append(ev)
                    if ev.passed_required:
                        current_passing.add((tf, ev.symbol))
                        passing_evals.append(ev)

            transitions = append_signals_log(
                log_path,
                passing_evals,
                recorded_keys=recorded_keys,
                scan_ts=cur,
                cfg=CONFIG,
                all_evals=all_evals,
            )
            if args.telegram:
                new_sigs = [e for e in passing_evals if e.is_new]
                if new_sigs:
                    msg_lines = ["New US Tight-Coil Breakouts:"]
                    for e in new_sigs:
                        status_tag = " (forming)" if e.is_forming else " (confirmed)"
                        vol_tag = f" RVol={e.rvol_ratio:.2f}x" if e.rvol_ratio is not None else f" VolX={e.vol_ratio:.2f}x"
                        msg_lines.append(
                            f"{e.symbol} [{e.timeframe}]{status_tag} C={e.close:.2f} "
                            f"Score={e.quality_score}/3 Coil={e.coil_width_pct:.2f}%{vol_tag}"
                        )
                    send_telegram_alert("\n".join(msg_lines))
                if args.telegram_confirm and (transitions["confirmed"] or transitions["faded"]):
                    follow_lines = ["US Signal Close Updates:"]
                    for r in transitions["confirmed"]:
                        follow_lines.append(f"CONFIRMED: {r['symbol']} [{r['timeframe']}] bar={r['timestamp']} C={r['close']}")
                    for r in transitions["faded"]:
                        follow_lines.append(f"FADED: {r['symbol']} [{r['timeframe']}] bar={r['timestamp']}")
                    send_telegram_alert("\n".join(follow_lines))

            prev_passing = current_passing
            report = format_scan_report(
                results_by_tf,
                timeframes=timeframes,
                near_mode=args.near,
                volume_mode=args.volume,
                closed_only=args.closed_only,
                scan_ts=cur,
                no_data_symbols=no_data,
                skipped_short=skipped_short,
                invalid_symbols=invalid_syms,
                cfg=CONFIG,
            )
            print(report)
            print(
                f"\nScan completed in {elapsed:.2f}s across {len(valid_symbols)} symbols "
                f"| REST calls={scan_stats.get('rest_calls', 0)} "
                f"| Throttle events={scan_stats.get('throttle_events', 0)}"
                f" | Illiquid skipped={len(scan_stats.get('illiquid', {}) or {})}."
            )
            if not args.once and elapsed > args.interval:
                logger.warning(
                    "Scan took %.2fs, exceeding configured --interval %ds; consider a longer interval or smaller universe.",
                    elapsed,
                    args.interval,
                )

            if args.once:
                break

            sleep_sec = max(1.0, args.interval - elapsed)
            time.sleep(sleep_sec)

    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        stop = getattr(provider, "stop", None)
        if callable(stop):
            stop()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
