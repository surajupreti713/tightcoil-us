"""US market data layer: NYSE calendar, caching, rate limiting, universes, and providers.

Providers:
- ``YFinanceProvider`` (default, free, no keys) - Yahoo Finance via ``yfinance``.
- ``AlpacaProvider`` (optional) - Alpaca Market Data API v2 (free Basic plan works: full-market SIP
  history delayed 15 minutes, or real-time IEX-only). Set ``ALPACA_API_KEY_ID`` / ``ALPACA_API_SECRET_KEY``.

All timestamps are timezone-aware US/Eastern (``ET``). Intraday bars are anchored to the 09:30 ET open:
15m bars start at 09:30, 09:45, ... 15:45; 1h bars start at 09:30, 10:30, ... 15:30 (the 15:30 bar is 30m).
"""

from __future__ import annotations

import csv
import datetime as dt
import functools
import io
import json
import logging
import os
import random
import re
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

ET = ZoneInfo("America/New_York")
MARKET_TZ = ET

SESSION_OPEN = dt.time(9, 30)
SESSION_CLOSE = dt.time(16, 0)
EARLY_CLOSE = dt.time(13, 0)
OPEN_MINUTE = 9 * 60 + 30
#: Minutes after the close before a session's daily bar is treated as final by caches.
CLOSE_SETTLE_MINUTES = 5

TIMEFRAME_MINUTES: Dict[str, int] = {
    "15m": 15,
    "1h": 60,
    "1d": 1440,
    "1w": 10080,
}

UNIVERSE_DIR = Path(__file__).resolve().parent / "universe"

INDEX_SOURCES: Dict[str, Dict[str, Any]] = {
    "sp500": {
        "title": "S&P 500",
        "url": "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
        "min_count": 480,
    },
    "nasdaq100": {
        "title": "Nasdaq-100",
        "url": "https://en.wikipedia.org/wiki/Nasdaq-100",
        "min_count": 95,
    },
    "sp400": {
        "title": "S&P MidCap 400",
        "url": "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies",
        "min_count": 370,
    },
    "sp600": {
        "title": "S&P SmallCap 600",
        "url": "https://en.wikipedia.org/wiki/List_of_S%26P_600_companies",
        "min_count": 560,
    },
}

logger = logging.getLogger("screener.providers")

_RUNTIME_SECRETS: set[str] = set()
_SECRET_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------
def register_secret(value: Optional[str]) -> None:
    """Register a runtime secret (API key, token, etc.) for automatic log redaction."""
    if value and len(value.strip()) >= 4:
        with _SECRET_LOCK:
            _RUNTIME_SECRETS.add(value.strip())


class SecretRedactionFilter(logging.Filter):
    """Logging filter masking API keys, auth headers, and Telegram tokens."""

    _BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-_\.=+/]+")
    _TELEGRAM_RE = re.compile(r"\bbot\d+:[A-Za-z0-9_-]{16,}\b")
    _KV_RE = re.compile(
        r"""(?i)(['"]?(?:apca-api-key-id|apca-api-secret-key|api_key|apiKey|secret_key|secretKey|access_token|refresh_token|token)['"]?\s*[:=]\s*['"]?)([^'"\s,}]+)"""
    )
    _SENSITIVE_ENV_VARS = (
        "ALPACA_API_KEY_ID",
        "ALPACA_API_SECRET_KEY",
        "APCA_API_KEY_ID",
        "APCA_API_SECRET_KEY",
        "TELEGRAM_BOT_TOKEN",
    )

    @classmethod
    def redact_text(cls, text: str) -> str:
        if not text:
            return text
        out = cls._BEARER_RE.sub("Bearer [REDACTED]", text)
        out = cls._TELEGRAM_RE.sub("bot[REDACTED]", out)
        out = cls._KV_RE.sub(r"\1[REDACTED]", out)
        secrets_to_mask: List[str] = []
        for var in cls._SENSITIVE_ENV_VARS:
            v = os.environ.get(var, "").strip()
            if len(v) >= 4:
                secrets_to_mask.append(v)
        with _SECRET_LOCK:
            secrets_to_mask.extend(_RUNTIME_SECRETS)
        for sec in sorted(set(secrets_to_mask), key=len, reverse=True):
            if sec in out:
                out = out.replace(sec, "[REDACTED]")
        return out

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        redacted = self.redact_text(rendered)
        if redacted != rendered:
            record.msg = redacted
            record.args = ()
        return True


def install_secret_redaction_filter() -> None:
    """Attach SecretRedactionFilter to root, screener, provider, and HTTP loggers."""
    flt = SecretRedactionFilter()
    for name in (None, "screener", "screener.providers", "urllib3", "requests", "yfinance"):
        target_logger = logging.getLogger(name)
        if not any(isinstance(f, SecretRedactionFilter) for f in target_logger.filters):
            target_logger.addFilter(flt)
        for handler in target_logger.handlers:
            if not any(isinstance(f, SecretRedactionFilter) for f in handler.filters):
                handler.addFilter(flt)


install_secret_redaction_filter()


# ---------------------------------------------------------------------------
# Time & NYSE trading calendar
# ---------------------------------------------------------------------------
def now_et() -> dt.datetime:
    """Return the current timezone-aware datetime in US/Eastern."""
    return dt.datetime.now(ET)


def to_et(ts: dt.datetime) -> dt.datetime:
    """Convert (or localize a naive) datetime to US/Eastern."""
    return ts.astimezone(ET) if ts.tzinfo is not None else ts.replace(tzinfo=ET)


def _easter_sunday(year: int) -> dt.date:
    """Gregorian Easter Sunday (anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    """n-th (1-based) ``weekday`` of a month; n=-1 returns the last one."""
    if n > 0:
        first = dt.date(year, month, 1)
        offset = (weekday - first.weekday()) % 7
        return first + dt.timedelta(days=offset + 7 * (n - 1))
    nxt = dt.date(year + (month == 12), (month % 12) + 1, 1)
    last = nxt - dt.timedelta(days=1)
    return last - dt.timedelta(days=(last.weekday() - weekday) % 7)


def _observed(d: dt.date) -> dt.date:
    """Saturday holidays are observed Friday, Sunday holidays Monday."""
    if d.weekday() == 5:
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


#: Unscheduled full-day NYSE closures (national days of mourning, weather, etc.).
SPECIAL_CLOSURES: FrozenSet[dt.date] = frozenset(
    {
        dt.date(2001, 9, 11), dt.date(2001, 9, 12), dt.date(2001, 9, 13), dt.date(2001, 9, 14),
        dt.date(2004, 6, 11),
        dt.date(2007, 1, 2),
        dt.date(2012, 10, 29), dt.date(2012, 10, 30),
        dt.date(2018, 12, 5),
        dt.date(2025, 1, 9),
    }
)


@functools.lru_cache(maxsize=64)
def nyse_holidays(year: int) -> FrozenSet[dt.date]:
    """Full-day NYSE holidays for ``year`` (rule-based, plus known special closures)."""
    hs: set[dt.date] = set()
    ny = dt.date(year, 1, 1)
    # NYSE does not close on Friday Dec 31 when Jan 1 falls on a Saturday.
    if ny.weekday() == 6:
        hs.add(dt.date(year, 1, 2))
    elif ny.weekday() < 5:
        hs.add(ny)
    if year >= 1998:
        hs.add(_nth_weekday(year, 1, 0, 3))  # Martin Luther King Jr. Day
    hs.add(_nth_weekday(year, 2, 0, 3))  # Washington's Birthday
    hs.add(_easter_sunday(year) - dt.timedelta(days=2))  # Good Friday
    hs.add(_nth_weekday(year, 5, 0, -1))  # Memorial Day
    if year >= 2022:
        hs.add(_observed(dt.date(year, 6, 19)))  # Juneteenth
    hs.add(_observed(dt.date(year, 7, 4)))  # Independence Day
    hs.add(_nth_weekday(year, 9, 0, 1))  # Labor Day
    hs.add(_nth_weekday(year, 11, 3, 4))  # Thanksgiving
    hs.add(_observed(dt.date(year, 12, 25)))  # Christmas
    hs.update(d for d in SPECIAL_CLOSURES if d.year == year)
    return frozenset(d for d in hs if d.year == year and d.weekday() < 5)


@functools.lru_cache(maxsize=64)
def nyse_early_closes(year: int) -> FrozenSet[dt.date]:
    """13:00 ET early-close sessions: Jul 3 (Mon-Thu), day after Thanksgiving, Christmas Eve."""
    hols = nyse_holidays(year)
    out: set[dt.date] = set()
    jul3 = dt.date(year, 7, 3)
    if jul3.weekday() <= 3 and jul3 not in hols:
        out.add(jul3)
    out.add(_nth_weekday(year, 11, 3, 4) + dt.timedelta(days=1))
    xmas_eve = dt.date(year, 12, 24)
    if xmas_eve.weekday() < 5 and xmas_eve not in hols:
        out.add(xmas_eve)
    return frozenset(out)


def is_trading_day(d: dt.date) -> bool:
    """True when NYSE holds a regular session on ``d``."""
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def is_early_close(d: dt.date) -> bool:
    return d in nyse_early_closes(d.year)


def session_close_time(d: dt.date) -> dt.time:
    return EARLY_CLOSE if is_early_close(d) else SESSION_CLOSE


def session_bounds(d: dt.date) -> Tuple[dt.datetime, dt.datetime]:
    """(open, close) ET datetimes of the regular session on ``d`` (no trading-day check)."""
    return (
        dt.datetime.combine(d, SESSION_OPEN, tzinfo=ET),
        dt.datetime.combine(d, session_close_time(d), tzinfo=ET),
    )


def session_close_minute(d: dt.date) -> int:
    t = session_close_time(d)
    return t.hour * 60 + t.minute


def previous_trading_day(d: dt.date) -> dt.date:
    """Most recent trading day strictly before ``d``."""
    cur = d - dt.timedelta(days=1)
    while not is_trading_day(cur):
        cur -= dt.timedelta(days=1)
    return cur


def latest_trading_day(d: dt.date) -> dt.date:
    """``d`` if it is a trading day, else the previous trading day."""
    return d if is_trading_day(d) else previous_trading_day(d)


def next_trading_day(d: dt.date) -> dt.date:
    cur = d + dt.timedelta(days=1)
    while not is_trading_day(cur):
        cur += dt.timedelta(days=1)
    return cur


def trading_days_between(start: dt.date, end: dt.date) -> List[dt.date]:
    out: List[dt.date] = []
    cur = start
    while cur <= end:
        if is_trading_day(cur):
            out.append(cur)
        cur += dt.timedelta(days=1)
    return out


def last_session_close(now: dt.datetime) -> dt.datetime:
    """Timestamp (close + settle buffer, e.g. 16:05 ET) of the most recent *completed* NYSE session."""
    now = to_et(now)
    d = latest_trading_day(now.date())
    close = session_bounds(d)[1] + dt.timedelta(minutes=CLOSE_SETTLE_MINUTES)
    if now < close:
        d = previous_trading_day(d)
        close = session_bounds(d)[1] + dt.timedelta(minutes=CLOSE_SETTLE_MINUTES)
    return close


def intraday_bar_start(ts: dt.datetime, timeframe: str) -> Optional[dt.datetime]:
    """Session-anchored (09:30) start of the 15m/1h bar containing ``ts``; None outside the session."""
    t = to_et(ts)
    d = t.date()
    if not is_trading_day(d):
        return None
    mins = t.hour * 60 + t.minute
    if mins < OPEN_MINUTE or mins >= session_close_minute(d):
        return None
    step = TIMEFRAME_MINUTES[timeframe]
    bar_min = OPEN_MINUTE + ((mins - OPEN_MINUTE) // step) * step
    return dt.datetime.combine(d, dt.time(bar_min // 60, bar_min % 60), tzinfo=ET)


def intraday_bar_end(bar_start: dt.datetime, timeframe: str) -> dt.datetime:
    """End of an intraday bar, capped at the session close (e.g. the 15:30 1h bar ends 16:00)."""
    s = to_et(bar_start)
    return min(s + dt.timedelta(minutes=TIMEFRAME_MINUTES[timeframe]), session_bounds(s.date())[1])


def session_bar_starts(d: dt.date, timeframe: str) -> List[dt.datetime]:
    """All 15m/1h bar start times of the regular session on ``d``."""
    if not is_trading_day(d):
        return []
    open_dt, close_dt = session_bounds(d)
    step = dt.timedelta(minutes=TIMEFRAME_MINUTES[timeframe])
    out: List[dt.datetime] = []
    cur = open_dt
    while cur < close_dt:
        out.append(cur)
        cur += step
    return out


def bars_per_session(timeframe: str, d: Optional[dt.date] = None) -> int:
    """Number of bars in a regular (or the given) session: 15m -> 26, 1h -> 7."""
    if d is None:
        return 26 if timeframe == "15m" else 7
    return len(session_bar_starts(d, timeframe))


def normalize_us_symbol(symbol: str) -> str:
    """Canonical internal ticker: upper-case, class shares with a dot (``BRK.B``), indices keep ``^``."""
    s = str(symbol or "").strip().upper()
    if not s or s.startswith("^"):
        return s
    s = s.replace("/", ".")
    if re.fullmatch(r"[A-Z]{1,6}-[A-Z]", s):
        s = s.replace("-", ".")
    return s


# ---------------------------------------------------------------------------
# Candle utilities
# ---------------------------------------------------------------------------
def split_date_ranges(
    start_dt: dt.datetime,
    end_dt: dt.datetime,
    max_days: int,
) -> List[Tuple[dt.datetime, dt.datetime]]:
    """Split [start_dt, end_dt] into chunks each spanning at most ``max_days`` days."""
    if max_days <= 0:
        raise ValueError("max_days must be positive")
    if start_dt > end_dt:
        return []

    chunks: List[Tuple[dt.datetime, dt.datetime]] = []
    cursor = start_dt
    step = dt.timedelta(days=max_days)
    while cursor <= end_dt:
        chunk_end = min(cursor + step - dt.timedelta(minutes=1), end_dt)
        if chunk_end < cursor:
            chunk_end = end_dt
        chunks.append((cursor, chunk_end))
        if chunk_end >= end_dt:
            break
        cursor = chunk_end + dt.timedelta(minutes=1)
    return chunks


def normalize_ohlcv_df(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """Normalize OHLCV DataFrame columns and a US/Eastern DatetimeIndex."""
    if df is None or df.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = out.columns.get_level_values(0)

    col_map = {str(c).strip().lower(): c for c in out.columns}
    required = ["open", "high", "low", "close", "volume"]
    missing = [c for c in required if c not in col_map]
    if missing:
        raise ValueError(f"Missing OHLCV columns: {missing}")

    out = out[[col_map[c] for c in required]].copy()
    out.columns = required

    idx = pd.to_datetime(out.index)
    if idx.tz is None:
        idx = idx.tz_localize(ET)
    else:
        idx = idx.tz_convert(ET)
    if timeframe in ("1d", "1w"):
        idx = idx.normalize()
    out.index = idx
    out.index.name = "timestamp"

    for c in required:
        out[c] = pd.to_numeric(out[c], errors="coerce")
    out = out.dropna(subset=["open", "high", "low", "close"])
    out["volume"] = out["volume"].fillna(0.0)
    out = out.sort_index()
    out = out[~out.index.duplicated(keep="last")]
    return out


def resample_daily_to_weekly(daily_df: Optional[pd.DataFrame]) -> pd.DataFrame:
    """Aggregate daily OHLCV candles into Monday-anchored weekly candles."""
    cols = ["open", "high", "low", "close", "volume"]
    if daily_df is None or daily_df.empty:
        return pd.DataFrame(columns=cols)
    work = daily_df.sort_index()
    idx = work.index
    if idx.tz is None:
        idx = idx.tz_localize(ET)
    else:
        idx = idx.tz_convert(ET)
    week_starts = idx.normalize() - pd.to_timedelta(idx.weekday, unit="D")
    grouped = work.groupby(week_starts, sort=True)
    weekly = pd.DataFrame(
        {
            "open": grouped["open"].first(),
            "high": grouped["high"].max(),
            "low": grouped["low"].min(),
            "close": grouped["close"].last(),
            "volume": grouped["volume"].sum(),
        }
    )
    weekly.index.name = "timestamp"
    return weekly.dropna(subset=["open", "high", "low", "close"])


def remove_double_counted_volume(
    df: pd.DataFrame, daily_volume: Dict[dt.date, float], tolerance: float = 1.02
) -> pd.DataFrame:
    """Undo Yahoo's double-counted intraday volume.

    Yahoo sometimes adds the day's running total to one intraday bar a second time, so that bar shows at least as
    much volume as the whole session before it. A session is only touched when its bars add up to more than that
    day's official volume, which real trading cannot do; the most outsized such bar is then corrected first.
    """
    if df is None or df.empty or not daily_volume:
        return df
    days = pd.Series(df.index.date, index=range(len(df)))
    vol = df["volume"].to_numpy(dtype=float, copy=True)
    totals = pd.Series(vol).groupby(days).sum()
    changed = False
    for day, total in totals.items():
        official = float(daily_volume.get(day) or 0.0)
        if not official > 0 or total <= official * tolerance:
            continue
        pos = np.flatnonzero((days == day).to_numpy())
        v = vol[pos].copy()
        # The repeated total also holds the part of its own bar traded before the repeat: at most half of the rest.
        room: Dict[int, float] = {}
        while len(room) < 3 and v.sum() - sum(room.values()) > official * tolerance:
            before = np.cumsum(v) - v
            suspects = [i for i in range(1, len(v)) if i not in room and 0 < before[i] <= v[i]]
            if not suspects:
                break
            i = max(suspects, key=lambda k: v[k])
            v[i] -= before[i]
            room[i] = v[i] / 2.0
        for i, most in room.items():
            v[i] -= min(max(v.sum() - official, 0.0), most)
        excess = v.sum() - official
        if v.sum() > official * tolerance:
            # A repeat inside the first bar has no earlier bar to compare with.
            if excess > v[0] / 2.0:
                continue  # not this pattern: leave the session as Yahoo sent it
            v[0] -= excess
        vol[pos] = np.round(v)
        changed = True
    if not changed:
        return df
    out = df.copy()
    out["volume"] = vol
    return out


def merge_candles(existing: Optional[pd.DataFrame], new_df: Optional[pd.DataFrame], timeframe: str) -> pd.DataFrame:
    """Merge cached candles with newly fetched candles, replacing overlapping/forming bars."""
    if existing is None or existing.empty:
        return normalize_ohlcv_df(new_df, timeframe) if new_df is not None else pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"]
        )
    if new_df is None or new_df.empty:
        return normalize_ohlcv_df(existing, timeframe)

    left = normalize_ohlcv_df(existing, timeframe)
    right = normalize_ohlcv_df(new_df, timeframe)
    combined = pd.concat([left, right], axis=0)
    combined = combined.sort_index()
    combined = combined[~combined.index.duplicated(keep="last")]
    return combined


def resample_to_session_hours(df: Optional[pd.DataFrame]) -> pd.DataFrame:
    """Aggregate 15m/30m regular-session bars into 09:30-anchored 1h bars (last bar 15:30-16:00)."""
    cols = ["open", "high", "low", "close", "volume"]
    if df is None or df.empty:
        return pd.DataFrame(columns=cols)
    work = df.sort_index()
    idx = work.index.tz_convert(ET) if work.index.tz is not None else work.index.tz_localize(ET)
    mins = idx.hour * 60 + idx.minute
    offset = ((np.asarray(mins) - OPEN_MINUTE) // 60) * 60 + OPEN_MINUTE
    keys = idx.normalize() + pd.to_timedelta(offset, unit="m")
    grouped = work.groupby(keys, sort=True)
    hourly = pd.DataFrame(
        {
            "open": grouped["open"].first(),
            "high": grouped["high"].max(),
            "low": grouped["low"].min(),
            "close": grouped["close"].last(),
            "volume": grouped["volume"].sum(),
        }
    )
    hourly.index.name = "timestamp"
    return hourly.dropna(subset=["open", "high", "low", "close"])


def _strip_in_progress_daily_bar(df: Optional[pd.DataFrame], now: dt.datetime) -> pd.DataFrame:
    """Exclude today's still-open daily candle so partial daily bars are never persisted to cache."""
    if df is None or df.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    now_local = to_et(now)
    close_dt = session_bounds(now_local.date())[1] + dt.timedelta(minutes=CLOSE_SETTLE_MINUTES)
    if now_local < close_dt:
        mask = df.index.date < now_local.date()
        return df.loc[mask].copy()
    return df


def bar_end_times(index: pd.DatetimeIndex, timeframe: str) -> List[dt.datetime]:
    """Close time of every bar in ``index`` (session-aware, early closes respected)."""
    out: List[dt.datetime] = []
    for ts in index:
        t = to_et(ts.to_pydatetime())
        if timeframe in ("15m", "1h"):
            out.append(intraday_bar_end(t, timeframe))
        elif timeframe == "1w":
            week_end = t.date() + dt.timedelta(days=4 - t.date().weekday())
            out.append(session_bounds(latest_trading_day(week_end))[1])
        else:
            out.append(session_bounds(t.date())[1])
    return out


def trim_incomplete_bars(df: Optional[pd.DataFrame], timeframe: str, data_end: dt.datetime) -> pd.DataFrame:
    """Drop bars that end after ``data_end`` (used when a feed is delayed, so partial bars never look closed)."""
    if df is None or df.empty:
        return df if df is not None else pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    end = to_et(data_end)
    keep = np.array([e <= end for e in bar_end_times(df.index, timeframe)], dtype=bool)
    return df.loc[keep].copy() if not keep.all() else df


def sanitize_candles(
    df: Optional[pd.DataFrame],
    timeframe: str,
    special_session_dates: Optional[Iterable[dt.date]] = None,
) -> Tuple[pd.DataFrame, int]:
    """Drop pre/post-market rows (outside 09:30 to the session close) and stray non-session rows.

    Returns ``(cleaned, dropped_count)``. Weekend/holiday rows are dropped unless the date is listed in
    ``special_session_dates`` or the row carries real volume (an unscheduled session the calendar misses).
    """
    if df is None or df.empty:
        return (
            pd.DataFrame(columns=["open", "high", "low", "close", "volume"]) if df is None else df,
            0,
        )
    idx = df.index
    if not isinstance(idx, pd.DatetimeIndex) or idx.tz is None:
        return df, 0
    idx = idx.tz_convert(ET)

    special_set = set(special_session_dates or ())
    keep = np.ones(len(df), dtype=bool)
    vols = (
        pd.to_numeric(df["volume"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        if "volume" in df.columns
        else np.zeros(len(df))
    )
    dates = idx.date
    minutes = np.asarray(idx.hour * 60 + idx.minute)

    if timeframe in ("15m", "1h"):
        close_by_date = {d: session_close_minute(d) for d in set(dates)}
        close_mins = np.array([close_by_date[d] for d in dates])
        keep &= (minutes >= OPEN_MINUTE) & (minutes < close_mins)
        # Non-trading-day bars: keep only explicit special sessions or multi-bar sessions with volume.
        counts: Dict[dt.date, int] = {}
        for d, ok, v in zip(dates, keep, vols):
            if ok and not is_trading_day(d) and v > 0:
                counts[d] = counts.get(d, 0) + 1
        for i, d in enumerate(dates):
            if keep[i] and not is_trading_day(d) and d not in special_set and counts.get(d, 0) < 2:
                keep[i] = False
    else:
        for i, d in enumerate(dates):
            if timeframe == "1w":
                continue
            if not is_trading_day(d) and d not in special_set and vols[i] <= 0:
                keep[i] = False

    dropped = int(len(df) - int(np.sum(keep)))
    if dropped > 0:
        return df.loc[keep].copy(), dropped
    return df, 0


def validate_candles(
    df: pd.DataFrame,
    timeframe: str,
    check_intra_session_gaps: bool = True,
    recent_sessions_for_gap_check: int = 5,
    recent_bars_for_gap_check: Optional[int] = None,
    special_session_dates: Optional[Iterable[dt.date]] = None,
) -> Tuple[bool, str]:
    """Validate candle integrity after dropping extended-hours/non-session rows."""
    if df is None or df.empty:
        return False, "empty dataframe"

    if df.index.tz is None:
        return False, "timestamps missing timezone"

    cleaned, dropped = sanitize_candles(df, timeframe, special_session_dates=special_session_dates)
    if dropped > 0:
        logger.info("Dropped %d extended-hours/non-session %s rows before validation", dropped, timeframe)

    if cleaned.empty:
        return False, "empty dataframe after filtering market hours"

    if not cleaned.index.is_monotonic_increasing:
        return False, "timestamps not sorted ascending"

    if cleaned.index.has_duplicates:
        return False, "duplicate timestamps present"

    for col in ("open", "high", "low", "close"):
        vals = cleaned[col].to_numpy(dtype=float)
        if not np.all(np.isfinite(vals)) or np.any(vals <= 0):
            return False, f"non-positive or non-finite values in {col}"

    if np.any(cleaned["high"].to_numpy(dtype=float) < cleaned["low"].to_numpy(dtype=float)):
        return False, "high < low"

    max_oc = np.maximum(cleaned["open"].to_numpy(dtype=float), cleaned["close"].to_numpy(dtype=float))
    min_oc = np.minimum(cleaned["open"].to_numpy(dtype=float), cleaned["close"].to_numpy(dtype=float))
    if np.any(cleaned["high"].to_numpy(dtype=float) + 1e-9 < max_oc):
        return False, "high < max(open, close)"
    if np.any(cleaned["low"].to_numpy(dtype=float) - 1e-9 > min_oc):
        return False, "low > min(open, close)"
    if np.any(cleaned["volume"].to_numpy(dtype=float) < 0):
        return False, "negative volume"

    idx = cleaned.index.tz_convert(ET)
    if timeframe in ("15m", "1h"):
        step_min = TIMEFRAME_MINUTES[timeframe]
        minutes = np.asarray(idx.hour * 60 + idx.minute)
        valid_align = ((minutes - OPEN_MINUTE) % step_min == 0) & (np.asarray(idx.second) == 0)
        if not np.all(valid_align):
            bad = idx[~valid_align][:3].tolist()
            anchor = "09:30 + k*15m" if timeframe == "15m" else ":30 (09:30-anchored)"
            return False, f"misaligned {timeframe} timestamps (expected {anchor}): {bad}"
        expected_step = dt.timedelta(minutes=step_min)
    else:
        expected_step = None

    if check_intra_session_gaps and expected_step is not None:
        dates = pd.Series(idx.date, index=idx)
        unique_dates = list(dict.fromkeys(dates.tolist()))
        check_dates = set(unique_dates[-recent_sessions_for_gap_check:]) if recent_sessions_for_gap_check > 0 else set()
        recent_cutoff_ts = (
            cleaned.index[-min(len(cleaned), recent_bars_for_gap_check)]
            if (recent_bars_for_gap_check is not None and recent_bars_for_gap_check > 0)
            else None
        )
        for day, group in cleaned.groupby(idx.date):
            if len(group) < 2:
                continue
            diffs = group.index.to_series().diff().dropna()
            bad_diffs = diffs[diffs != expected_step]
            if bad_diffs.empty:
                continue
            in_recent_sessions = day in check_dates
            in_recent_bars = recent_cutoff_ts is None or bool(bad_diffs.index[-1] >= recent_cutoff_ts)
            if in_recent_sessions and in_recent_bars:
                return False, f"intra-session gap on {day} ({bad_diffs.index[0].strftime('%H:%M')} delta={bad_diffs.iloc[0]})"
            logger.warning(
                "Older intra-session gap ignored for %s on %s (%s delta=%s)",
                timeframe,
                day,
                bad_diffs.index[0].strftime("%H:%M"),
                bad_diffs.iloc[0],
            )

    return True, "ok"


class RateLimiter:
    """Thread-safe global rate limiter enforcing min-delay, per-second, and per-minute limits."""

    def __init__(
        self,
        min_interval_sec: float = 0.40,
        max_per_second: int = 3,
        max_per_minute: int = 120,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self.max_per_second = max(1, int(max_per_second))
        self.max_per_minute = max(1, int(max_per_minute))
        self._clock = clock
        self._sleep = sleeper
        self._lock = threading.Lock()
        self._sec_calls: deque[float] = deque()
        self._min_calls: deque[float] = deque()
        self._last_call: Optional[float] = None
        self.throttle_events: int = 0

    def acquire(self) -> float:
        """Block until a request slot is available. Returns total seconds waited."""
        waited = 0.0
        while True:
            sleep_for = 0.0
            with self._lock:
                now = self._clock()
                while self._sec_calls and now - self._sec_calls[0] >= 1.0:
                    self._sec_calls.popleft()
                while self._min_calls and now - self._min_calls[0] >= 60.0:
                    self._min_calls.popleft()

                if self._last_call is not None and self.min_interval_sec > 0:
                    since_last = now - self._last_call
                    if since_last < self.min_interval_sec:
                        sleep_for = max(sleep_for, self.min_interval_sec - since_last)

                if len(self._sec_calls) >= self.max_per_second:
                    sleep_for = max(sleep_for, 1.0 - (now - self._sec_calls[0]) + 0.005)

                if len(self._min_calls) >= self.max_per_minute:
                    sleep_for = max(sleep_for, 60.0 - (now - self._min_calls[0]) + 0.01)

                if sleep_for <= 0.0:
                    self._last_call = now
                    self._sec_calls.append(now)
                    self._min_calls.append(now)
                    return waited

                self.throttle_events += 1

            if sleep_for > 1.0:
                logger.info("Rate limiter throttling for %.2fs", sleep_for)
            self._sleep(sleep_for)
            waited += sleep_for



# ---------------------------------------------------------------------------
# US index universes (live Wikipedia refresh with bundled offline fallback)
# ---------------------------------------------------------------------------
_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 TightCoilUS/1.0"
    ),
    "Accept": "text/html,text/csv,text/plain,*/*",
}


def read_symbol_lines(text: str) -> List[str]:
    """Parse a symbol list (one per line or whitespace/comma separated, ``#`` comments) into canonical tickers."""
    out: List[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0]
        for tok in re.split(r"[\s,;]+", line):
            sym = normalize_us_symbol(tok)
            if sym and sym not in seen:
                seen.add(sym)
                out.append(sym)
    return out


def load_bundled_universe(index: str) -> List[str]:
    """Return the bundled snapshot ``universe/<index>.txt`` (empty list if missing)."""
    path = UNIVERSE_DIR / f"{index}.txt"
    if not path.exists():
        return []
    return read_symbol_lines(path.read_text(encoding="utf-8", errors="ignore"))


def parse_index_constituents_html(html: str, min_count: int = 1) -> List[str]:
    """Extract the ticker column from the constituents table of a Wikipedia index page."""
    try:
        tables = pd.read_html(io.StringIO(html))
    except ImportError as exc:  # lxml / html5lib missing
        raise RuntimeError(f"HTML table parser unavailable ({exc}); pip install lxml") from exc
    best: List[str] = []
    for table in tables:
        cols = {str(c).strip().lower(): c for c in table.columns}
        col = cols.get("symbol") or cols.get("ticker") or cols.get("ticker symbol")
        if col is None:
            continue
        syms: List[str] = []
        for raw in table[col].astype(str).tolist():
            sym = normalize_us_symbol(raw)
            if re.fullmatch(r"[A-Z]{1,6}(\.[A-Z])?", sym or "") and sym not in syms:
                syms.append(sym)
        if len(syms) >= min_count and len(syms) > len(best):
            best = syms
    if not best:
        raise RuntimeError("No constituents table with a Symbol/Ticker column found")
    return best


def fetch_index_symbols(
    index: str,
    output_path: Optional[Path] = None,
    timeout: int = 25,
    allow_bundled_fallback: bool = True,
) -> List[str]:
    """Fetch current constituents of ``sp500`` / ``nasdaq100`` / ``sp400`` / ``sp600``.

    Live source is the Wikipedia constituents table. On any failure, falls back to the cached
    ``output_path`` file, then the bundled ``universe/<index>.txt`` snapshot.
    """
    key = index.strip().lower()
    if key not in INDEX_SOURCES:
        raise ValueError(f"Unknown index '{index}'. Choose from: {', '.join(INDEX_SOURCES)}")
    src = INDEX_SOURCES[key]
    try:
        resp = requests.get(src["url"], headers=_HTTP_HEADERS, timeout=timeout)
        resp.raise_for_status()
        syms = parse_index_constituents_html(resp.text, min_count=int(src["min_count"]))
        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            header = (
                f"# {src['title']} constituents refreshed from {src['url']} "
                f"at {now_et().strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
            )
            output_path.write_text(header + "\n".join(syms) + "\n", encoding="utf-8")
        return syms
    except Exception as exc:
        if not allow_bundled_fallback:
            raise
        logger.warning("Live %s list unavailable (%s); using cached/bundled list", src["title"], exc)
        if output_path is not None and output_path.exists():
            cached = read_symbol_lines(output_path.read_text(encoding="utf-8", errors="ignore"))
            if cached:
                return cached
        bundled = load_bundled_universe(key)
        if bundled:
            return bundled
        raise RuntimeError(f"No live, cached, or bundled {src['title']} list available") from exc


def fetch_sp500_symbols(output_path: Optional[Path] = None, timeout: int = 25) -> List[str]:
    return fetch_index_symbols("sp500", output_path=output_path, timeout=timeout)


def fetch_nasdaq100_symbols(output_path: Optional[Path] = None, timeout: int = 25) -> List[str]:
    return fetch_index_symbols("nasdaq100", output_path=output_path, timeout=timeout)


def fetch_midsmall_symbols(output_path: Optional[Path] = None, timeout: int = 25) -> List[str]:
    """S&P MidCap 400 + SmallCap 600 combined (deduplicated, mid caps first)."""
    combined: List[str] = []
    seen: set[str] = set()
    for idx_name in ("sp400", "sp600"):
        try:
            syms = fetch_index_symbols(idx_name, timeout=timeout)
        except Exception as exc:
            logger.warning("Skipping %s: %s", idx_name, exc)
            continue
        for s in syms:
            if s not in seen:
                seen.add(s)
                combined.append(s)
    if not combined:
        raise RuntimeError("Could not load S&P 400/600 constituents")
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            f"# S&P 400 + S&P 600 constituents at {now_et().strftime('%Y-%m-%d %H:%M:%S %Z')}\n" + "\n".join(combined) + "\n",
            encoding="utf-8",
        )
    return combined


#: Nasdaq Trader's daily directory of non-Nasdaq listings (NYSE, NYSE American, NYSE Arca, Cboe, ...).
NYSE_DIRECTORY_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
NYSE_MIN_COUNT = 1500

_NYSE_EXCLUDE_NAME = re.compile(
    r"(%|\bwarrants?\b|\brights?\b|\bpreferred\b|\bnotes? due\b|\bdebentures?\b|\bunits, each\b"
    r"|\bsubordinated\b|depositary shares, each representing (a )?1/|\bfund\b|\bmunicipal\b"
    r"|\bincome trust\b|\bterm trust\b)",
    re.IGNORECASE,
)


def parse_nyse_directory(text: str) -> List[str]:
    """Return NYSE-listed common stocks from Nasdaq Trader's ``otherlisted.txt``.

    Keeps exchange ``N`` (NYSE), non-ETF, non-test issues; drops preferreds (``$`` symbols), warrants,
    units and rights (``.W`` / ``.U`` / ``.R`` style suffixes), notes / baby bonds and closed-end funds.
    Share classes such as ``BRK.B`` are kept.
    """
    lines = [ln for ln in text.splitlines() if "|" in ln]
    if not lines:
        return []
    header = [h.strip().lower() for h in lines[0].split("|")]
    try:
        i_sym = header.index("act symbol")
        i_name = header.index("security name")
        i_exch = header.index("exchange")
        i_etf = header.index("etf")
        i_test = header.index("test issue")
    except ValueError as exc:
        raise RuntimeError(f"Unexpected NYSE directory header: {lines[0][:120]}") from exc
    out: List[str] = []
    seen: set[str] = set()
    for ln in lines[1:]:
        parts = ln.split("|")
        if len(parts) <= max(i_sym, i_name, i_exch, i_etf, i_test) or parts[0].startswith("File Creation"):
            continue
        sym, name = parts[i_sym].strip().upper(), parts[i_name].strip()
        if parts[i_exch].strip() != "N" or parts[i_etf].strip() != "N" or parts[i_test].strip() != "N":
            continue
        m = re.fullmatch(r"([A-Z]{1,5})(?:\.([A-Z]{1,2}))?", sym)
        if not m or (m.group(2) and m.group(2) not in ("A", "B", "C")):
            continue
        if _NYSE_EXCLUDE_NAME.search(name):
            continue
        norm = normalize_us_symbol(sym)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def fetch_nyse_symbols(output_path: Optional[Path] = None, timeout: int = 25) -> List[str]:
    """NYSE-listed common stocks (Nasdaq Trader symbol directory, refreshed daily).

    Falls back to the cached ``output_path`` file, then the bundled ``universe/nyse.txt`` snapshot.
    """
    try:
        resp = requests.get(NYSE_DIRECTORY_URL, headers=_HTTP_HEADERS, timeout=timeout)
        resp.raise_for_status()
        syms = parse_nyse_directory(resp.text)
        if len(syms) < NYSE_MIN_COUNT:
            raise RuntimeError(f"only {len(syms)} NYSE common stocks parsed (expected >= {NYSE_MIN_COUNT})")
        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(
                f"# NYSE common stocks from {NYSE_DIRECTORY_URL} at {now_et().strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
                + "\n".join(syms)
                + "\n",
                encoding="utf-8",
            )
        return syms
    except Exception as exc:
        logger.warning("Live NYSE list unavailable (%s); using cached/bundled list", exc)
        if output_path is not None and output_path.exists():
            cached = read_symbol_lines(output_path.read_text(encoding="utf-8", errors="ignore"))
            if cached:
                return cached
        bundled = load_bundled_universe("nyse")
        if bundled:
            return bundled
        raise RuntimeError("No live, cached, or bundled NYSE list available") from exc


NASDAQ_DIRECTORY_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
NASDAQ_MIN_COUNT = 2000


def parse_nasdaq_directory(text: str) -> List[str]:
    """Return Nasdaq-listed common stocks from Nasdaq Trader's ``nasdaqlisted.txt``.

    Keeps non-ETF, non-test issues that are not flagged deficient/delinquent/bankrupt; drops warrants, units,
    rights, preferreds, notes and funds by name (as for NYSE), and 5-letter symbols ending in W/U/R/P/Z
    (warrants, units, rights, preferreds) left over after that.
    """
    lines = [ln for ln in text.splitlines() if "|" in ln]
    if not lines:
        return []
    header = [h.strip().lower() for h in lines[0].split("|")]
    try:
        i_sym = header.index("symbol")
        i_name = header.index("security name")
        i_test = header.index("test issue")
        i_fin = header.index("financial status")
        i_etf = header.index("etf")
    except ValueError as exc:
        raise RuntimeError(f"Unexpected Nasdaq directory header: {lines[0][:120]}") from exc
    out: List[str] = []
    seen: set[str] = set()
    for ln in lines[1:]:
        parts = ln.split("|")
        if len(parts) <= max(i_sym, i_name, i_test, i_fin, i_etf) or parts[0].startswith("File Creation"):
            continue
        sym, name = parts[i_sym].strip().upper(), parts[i_name].strip()
        if parts[i_etf].strip() != "N" or parts[i_test].strip() != "N" or parts[i_fin].strip() not in ("N", ""):
            continue
        if not re.fullmatch(r"[A-Z]{1,5}", sym) or (len(sym) == 5 and sym[-1] in "WURPZ"):
            continue
        if _NYSE_EXCLUDE_NAME.search(name):
            continue
        norm = normalize_us_symbol(sym)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def fetch_nasdaq_symbols(output_path: Optional[Path] = None, timeout: int = 25) -> List[str]:
    """Nasdaq-listed common stocks (Nasdaq Trader symbol directory, refreshed daily).

    Falls back to the cached ``output_path`` file, then the bundled ``universe/nasdaq.txt`` snapshot.
    """
    try:
        resp = requests.get(NASDAQ_DIRECTORY_URL, headers=_HTTP_HEADERS, timeout=timeout)
        resp.raise_for_status()
        syms = parse_nasdaq_directory(resp.text)
        if len(syms) < NASDAQ_MIN_COUNT:
            raise RuntimeError(f"only {len(syms)} Nasdaq common stocks parsed (expected >= {NASDAQ_MIN_COUNT})")
        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(
                f"# Nasdaq-listed common stocks from {NASDAQ_DIRECTORY_URL} at "
                f"{now_et().strftime('%Y-%m-%d %H:%M:%S %Z')}\n" + "\n".join(syms) + "\n",
                encoding="utf-8",
            )
        return syms
    except Exception as exc:
        logger.warning("Live Nasdaq list unavailable (%s); using cached/bundled list", exc)
        if output_path is not None and output_path.exists():
            cached = read_symbol_lines(output_path.read_text(encoding="utf-8", errors="ignore"))
            if cached:
                return cached
        bundled = load_bundled_universe("nasdaq")
        if bundled:
            return bundled
        raise RuntimeError("No live, cached, or bundled Nasdaq list available") from exc


def format_yf_ticker(symbol: str) -> str:
    """Yahoo Finance ticker: class shares use a dash (``BRK-B``); indices (``^GSPC``) and suffixed
    foreign listings (``SHOP.TO``) are passed through unchanged."""
    clean = normalize_us_symbol(symbol)
    if clean.startswith("^"):
        return clean
    if re.fullmatch(r"[A-Z]{1,6}\.[A-Z]", clean):
        return clean.replace(".", "-")
    return clean


def format_alpaca_symbol(symbol: str) -> str:
    """Alpaca uses dotted class shares (``BRK.B``)."""
    return normalize_us_symbol(symbol)


class CandleDiskCache:
    """Per-provider, per-symbol, per-timeframe disk cache using parquet with CSV fallback."""

    def __init__(self, cache_dir: Path, fmt: str = "parquet") -> None:
        self.cache_dir = cache_dir
        self.fmt = fmt
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._meta_lock = threading.Lock()
        self._history_starts_path = self.cache_dir / "history_starts.json"

    def _history_key(self, symbol: str, timeframe: str) -> str:
        return f"{symbol.strip().upper()}:{timeframe}"

    def _read_history_starts(self) -> Dict[str, str]:
        if not self._history_starts_path.exists():
            return {}
        try:
            data = json.loads(self._history_starts_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get_history_start(self, symbol: str, timeframe: str) -> Optional[dt.datetime]:
        """Return persisted earliest available bar timestamp when full lookback did not exist."""
        with self._meta_lock:
            raw = self._read_history_starts().get(self._history_key(symbol, timeframe))
        if not raw:
            return None
        try:
            parsed = dt.datetime.fromisoformat(raw)
            return parsed.astimezone(ET) if parsed.tzinfo is not None else parsed.replace(tzinfo=ET)
        except Exception:
            return None

    def set_history_start(self, symbol: str, timeframe: str, first_ts: dt.datetime) -> None:
        """Persist earliest available bar timestamp for newly listed/limited-history symbols."""
        ts = first_ts.astimezone(ET) if first_ts.tzinfo is not None else first_ts.replace(tzinfo=ET)
        key = self._history_key(symbol, timeframe)
        with self._meta_lock:
            data = self._read_history_starts()
            data[key] = ts.isoformat()
            tmp = self._history_starts_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self._history_starts_path)

    def _path_for(self, symbol: str, timeframe: str) -> Path:
        safe = symbol.replace("/", "_").replace(":", "_")
        ext = "parquet" if self.fmt == "parquet" else "csv"
        return self.cache_dir / f"{safe}_{timeframe}.{ext}"

    def mtime(self, symbol: str, timeframe: str) -> Optional[dt.datetime]:
        safe = symbol.replace("/", "_").replace(":", "_")
        for path in (self._path_for(symbol, timeframe), self.cache_dir / f"{safe}_{timeframe}.csv"):
            if path.exists():
                return dt.datetime.fromtimestamp(path.stat().st_mtime, tz=ET)
        return None

    def load(self, symbol: str, timeframe: str) -> Optional[pd.DataFrame]:
        path = self._path_for(symbol, timeframe)
        safe = symbol.replace("/", "_").replace(":", "_")
        csv_path = self.cache_dir / f"{safe}_{timeframe}.csv"
        if path.exists() and self.fmt == "parquet":
            try:
                df = pd.read_parquet(path)
                return normalize_ohlcv_df(df, timeframe)
            except Exception as exc:
                logger.warning("Failed reading parquet cache %s: %s", path, exc)
        if csv_path.exists():
            try:
                df = pd.read_csv(csv_path, index_col=0)
                # Offsets differ across DST (-05:00 / -04:00): parse as UTC, then convert back to ET.
                df.index = pd.to_datetime(df.index, utc=True).tz_convert(ET)
                return normalize_ohlcv_df(df, timeframe)
            except Exception as exc:
                logger.warning("Failed reading csv cache %s: %s", csv_path, exc)
        return None

    def save(self, symbol: str, timeframe: str, df: pd.DataFrame, mtime: Optional[dt.datetime] = None) -> None:
        if df is None or df.empty:
            return
        norm = normalize_ohlcv_df(df, timeframe)
        path = self._path_for(symbol, timeframe)
        written_path: Optional[Path] = None
        if self.fmt == "parquet":
            try:
                norm.to_parquet(path)
                written_path = path
            except Exception as exc:
                logger.warning("Parquet save failed (%s), falling back to CSV", exc)
        if written_path is None:
            safe = symbol.replace("/", "_").replace(":", "_")
            csv_path = self.cache_dir / f"{safe}_{timeframe}.csv"
            norm.to_csv(csv_path)
            written_path = csv_path
        if mtime is not None and written_path is not None and written_path.exists():
            ts = (mtime.astimezone(ET) if mtime.tzinfo is not None else mtime.replace(tzinfo=ET)).timestamp()
            os.utime(written_path, (ts, ts))


class MarketDataProvider(ABC):
    """Abstract provider interface for US equity OHLCV market data."""

    name: str = "base"

    @abstractmethod
    def prepare(self, symbols: List[str], refresh_cache: bool = False) -> Tuple[List[str], List[str]]:
        """Initialize provider and map symbols. Returns (valid_symbols, unmapped_symbols)."""

    @abstractmethod
    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        lookback_days: int,
        refresh_cache: bool = False,
        asof: Optional[dt.datetime] = None,
    ) -> pd.DataFrame:
        """Fetch a normalized OHLCV DataFrame indexed in US/Eastern."""

    def prefetch_scan(
        self,
        symbols: List[str],
        timeframes: List[str],
        lookback_by_tf: Dict[str, int],
        refresh_cache: bool = False,
        asof: Optional[dt.datetime] = None,
    ) -> None:
        """Optional batch prefetch hook before per-symbol scan evaluation."""
        return None

    def get_scan_stats(self) -> Dict[str, int]:
        """Return REST/throttle counters for diagnostics."""
        return {"rest_calls": 0, "throttle_events": 0}

    def reset_scan_stats(self) -> None:
        """Reset per-scan counters."""
        return None



class _IncrementalBatchProvider(MarketDataProvider):
    """Shared cache planning + batched download logic for yfinance and Alpaca.

    Subclasses implement :meth:`_download_batch` returning ``{symbol: raw_ohlcv_frame}`` for one timeframe.
    Cached candles are topped up incrementally: a full backfill when the cache is missing/short, otherwise
    only the last few sessions are re-downloaded (overlapping/forming bars are replaced on merge).
    """

    name = "batch"
    batch_size: int = 40
    #: Seconds between intraday refreshes of the same symbol/timeframe while a session is open.
    min_refresh_seconds: int = 60

    def __init__(self, cache_dir: Path, cache_format: str = "parquet", batch_size: Optional[int] = None) -> None:
        self.cache_dir = cache_dir / self.name
        self.cache = CandleDiskCache(self.cache_dir, fmt=cache_format)
        if batch_size is not None:
            self.batch_size = max(1, int(batch_size))
        self._rest_calls = 0
        self._prefetched_in_scan: set[Tuple[str, str]] = set()
        self._batch_missed: set[Tuple[str, str]] = set()

    # -- stats ---------------------------------------------------------------
    def reset_scan_stats(self) -> None:
        self._rest_calls = 0
        self._prefetched_in_scan.clear()

    def get_scan_stats(self) -> Dict[str, int]:
        return {"rest_calls": self._rest_calls, "throttle_events": 0}

    def prepare(self, symbols: List[str], refresh_cache: bool = False) -> Tuple[List[str], List[str]]:
        out: List[str] = []
        for s in symbols:
            sym = normalize_us_symbol(s)
            if sym and sym not in out:
                out.append(sym)
        return out, []

    # -- hooks ---------------------------------------------------------------
    @staticmethod
    def _effective_days(timeframe: str, lookback_days: int) -> int:
        return lookback_days

    def _data_end(self, now: dt.datetime) -> dt.datetime:
        """Latest timestamp the feed can serve (``now`` for real-time feeds)."""
        return now

    @abstractmethod
    def _download_batch(
        self, symbols: List[str], timeframe: str, fetch_days: int, end_dt: dt.datetime
    ) -> Dict[str, pd.DataFrame]:
        """Download ``fetch_days`` of ``timeframe`` bars ending at ``end_dt`` for ``symbols``."""

    # -- planning --------------------------------------------------------------
    def _plan_fetch(
        self,
        symbol: str,
        timeframe: str,
        lookback_days: int,
        refresh_cache: bool,
        now: dt.datetime,
        end_dt: dt.datetime,
    ) -> Tuple[Optional[pd.DataFrame], bool, bool, int]:
        effective_days = self._effective_days(timeframe, lookback_days)
        cached = None if refresh_cache else self.cache.load(symbol, timeframe)
        cache_mtime = None if refresh_cache else self.cache.mtime(symbol, timeframe)
        recorded_start = None if refresh_cache else self.cache.get_history_start(symbol, timeframe)
        need_backfill = cached is None or cached.empty
        need_recent = False

        if not need_backfill:
            first_ts = cached.index[0].to_pydatetime()
            last_ts = cached.index[-1].to_pydatetime()
            expected_start = end_dt - dt.timedelta(days=max(1, effective_days - 14))
            if recorded_start is not None and first_ts <= recorded_start + dt.timedelta(days=7):
                need_backfill = False
            elif first_ts > expected_start:
                need_backfill = True
            if not need_backfill:
                session_day = latest_trading_day(end_dt.date())
                open_dt, close_dt = session_bounds(session_day)
                if end_dt < open_dt:
                    session_day = previous_trading_day(session_day)
                    open_dt, close_dt = session_bounds(session_day)
                settled = close_dt + dt.timedelta(minutes=2)
                if timeframe == "1w":
                    week_anchor = session_day - dt.timedelta(days=session_day.weekday())
                    bar_stale = last_ts.date() < week_anchor
                else:
                    bar_stale = last_ts.date() < session_day
                if end_dt >= settled:
                    if cache_mtime is None or cache_mtime < settled or bar_stale:
                        need_recent = True
                else:
                    if cache_mtime is None or (now - cache_mtime).total_seconds() >= self.min_refresh_seconds:
                        need_recent = True
        return cached, need_backfill, need_recent, effective_days

    @staticmethod
    def _recent_days(timeframe: str) -> int:
        return 21 if timeframe == "1w" else (10 if timeframe == "1d" else 5)

    def _store(
        self,
        sym: str,
        tf: str,
        cached_df: Optional[pd.DataFrame],
        fresh: pd.DataFrame,
        is_backfill: bool,
        eff_days: int,
        now: dt.datetime,
        end_dt: dt.datetime,
    ) -> pd.DataFrame:
        merged = merge_candles(cached_df, fresh, tf)
        if is_backfill and not merged.empty:
            requested_start = end_dt - dt.timedelta(days=eff_days)
            earliest = merged.index[0].to_pydatetime()
            if earliest > requested_start + dt.timedelta(days=7):
                self.cache.set_history_start(sym, tf, earliest)
        self.cache.save(sym, tf, merged, mtime=now)
        return merged

    # -- public API ------------------------------------------------------------
    def prefetch_scan(
        self,
        symbols: List[str],
        timeframes: List[str],
        lookback_by_tf: Dict[str, int],
        refresh_cache: bool = False,
        asof: Optional[dt.datetime] = None,
    ) -> None:
        """Batch downloads (``batch_size`` tickers per call) that warm the per-symbol disk cache."""
        now = now_et()
        end_dt = min(asof, now) if asof is not None else now
        mark_bulk_misses = len(symbols) > 25
        for tf in timeframes:
            lookback_days = int(lookback_by_tf.get(tf, 60))
            eff_days = self._effective_days(tf, lookback_days)
            recent_days = self._recent_days(tf)
            groups: Dict[int, List[Tuple[str, Optional[pd.DataFrame], bool]]] = {}
            for raw_sym in symbols:
                sym = normalize_us_symbol(raw_sym)
                if not sym:
                    continue
                cached, need_backfill, need_recent, _ = self._plan_fetch(sym, tf, lookback_days, refresh_cache, now, end_dt)
                if need_backfill or need_recent:
                    fetch_days = max(eff_days, recent_days) if need_backfill else recent_days
                    groups.setdefault(fetch_days, []).append((sym, cached, need_backfill))
                else:
                    self._prefetched_in_scan.add((sym, tf))

            for fetch_days, items in groups.items():
                for i in range(0, len(items), self.batch_size):
                    chunk = items[i : i + self.batch_size]
                    try:
                        frames = self._download_batch([s for s, _, _ in chunk], tf, fetch_days, end_dt)
                    except Exception as exc:
                        logger.warning("%s batch download failed for %s (%d symbols): %s", self.name, tf, len(chunk), exc)
                        continue
                    for sym, cached_df, is_backfill in chunk:
                        sub = frames.get(sym)
                        norm: Optional[pd.DataFrame] = None
                        if sub is not None and not sub.empty:
                            try:
                                norm = normalize_ohlcv_df(sub, tf)
                            except ValueError:
                                norm = None
                        if norm is None or norm.empty:
                            if mark_bulk_misses:
                                self._batch_missed.add((sym, tf))
                            continue
                        self._batch_missed.discard((sym, tf))
                        self._store(sym, tf, cached_df, norm, is_backfill, eff_days, now, end_dt)
                        self._prefetched_in_scan.add((sym, tf))

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        lookback_days: int,
        refresh_cache: bool = False,
        asof: Optional[dt.datetime] = None,
    ) -> pd.DataFrame:
        symbol = normalize_us_symbol(symbol)
        now = now_et()
        end_dt = min(asof, now) if asof is not None else now

        cached, need_backfill, need_recent, effective_days = self._plan_fetch(
            symbol, timeframe, lookback_days, refresh_cache, now, end_dt
        )
        df = cached
        skip_seq = not refresh_cache and (
            (symbol, timeframe) in self._batch_missed or (symbol, timeframe) in self._prefetched_in_scan
        )
        if (need_backfill or need_recent) and not skip_seq:
            recent_days = self._recent_days(timeframe)
            fetch_days = max(effective_days, recent_days) if need_backfill else recent_days
            frames = self._download_batch([symbol], timeframe, fetch_days, end_dt)
            raw = frames.get(symbol)
            if raw is not None and not raw.empty:
                norm = normalize_ohlcv_df(raw, timeframe)
                df = self._store(symbol, timeframe, df, norm, need_backfill, effective_days, now, end_dt)
            elif df is None:
                df = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

        if df is not None and not df.empty and asof is None:
            df = self._finalize_live(df, timeframe, now)
        if asof is not None and df is not None and not df.empty:
            if timeframe in ("1d", "1w"):
                df = df[df.index <= pd.Timestamp(asof.date(), tz=ET)]
            else:
                df = df[df.index <= pd.Timestamp(asof)]
        return df if df is not None else pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

    def _finalize_live(self, df: pd.DataFrame, timeframe: str, now: dt.datetime) -> pd.DataFrame:
        """Hook for feed-specific cleanup of the live tail (default: none)."""
        return df


class YFinanceProvider(_IncrementalBatchProvider):
    """Yahoo Finance provider (free, no keys). Regular-session bars, ``auto_adjust=False``.

    History limits imposed by Yahoo: 15m ~60 days, 1h ~730 days, daily/weekly unlimited.
    """

    name = "yfinance"
    batch_size = 40

    @staticmethod
    def _effective_days(timeframe: str, lookback_days: int) -> int:
        if timeframe == "15m":
            return min(lookback_days, 59)
        if timeframe == "1h":
            return min(lookback_days, 720)
        return lookback_days

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        lookback_days: int,
        refresh_cache: bool = False,
        asof: Optional[dt.datetime] = None,
    ) -> pd.DataFrame:
        df = super().fetch_ohlcv(symbol, timeframe, lookback_days, refresh_cache=refresh_cache, asof=asof)
        if timeframe not in ("15m", "1h") or df is None or df.empty:
            return df
        # Cleaned on the way out: the disk cache keeps Yahoo's own numbers. Uses cached daily bars only (no request).
        sym = normalize_us_symbol(symbol)
        daily = self.cache.load(sym, "1d")
        if daily is None or daily.empty:
            return df
        official = {ts.date(): float(v) for ts, v in daily["volume"].items() if pd.notna(v)}
        daily_at, intraday_at = self.cache.mtime(sym, "1d"), self.cache.mtime(sym, timeframe)
        if daily_at is None or intraday_at is None or daily_at < intraday_at - dt.timedelta(seconds=30):
            # The latest daily bar may have been saved mid-session and be too low to compare with.
            official.pop(daily.index[-1].date(), None)
        return remove_double_counted_volume(df, official)

    @staticmethod
    def _extract_ticker_slice(raw: pd.DataFrame, ticker: str) -> pd.DataFrame:
        if raw is None or raw.empty:
            return pd.DataFrame()
        if not isinstance(raw.columns, pd.MultiIndex):
            return raw
        lvl0 = set(map(str, raw.columns.get_level_values(0)))
        lvl1 = set(map(str, raw.columns.get_level_values(1)))
        if ticker in lvl0:
            sub = raw[ticker]
        elif ticker in lvl1:
            sub = raw.xs(ticker, axis=1, level=1)
        else:
            return pd.DataFrame()
        if isinstance(sub, pd.Series):
            return pd.DataFrame()
        return sub.dropna(how="all")

    def _download_batch(
        self, symbols: List[str], timeframe: str, fetch_days: int, end_dt: dt.datetime
    ) -> Dict[str, pd.DataFrame]:
        import warnings

        import yfinance as yf

        tickers = [format_yf_ticker(s) for s in symbols]
        arg = tickers[0] if len(tickers) == 1 else tickers
        yf_interval = "1wk" if timeframe == "1w" else timeframe
        self._rest_calls += 1
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            raw = yf.download(
                arg,
                period=f"{fetch_days}d",
                interval=yf_interval,
                group_by="ticker",
                auto_adjust=False,
                prepost=False,
                progress=False,
                threads=len(tickers) > 1,
            )
        out: Dict[str, pd.DataFrame] = {}
        if raw is None or raw.empty:
            return out
        for sym, ticker in zip(symbols, tickers):
            sub = self._extract_ticker_slice(raw, ticker)
            if sub is not None and not sub.empty:
                out[sym] = sub
        return out


class AlpacaProvider(_IncrementalBatchProvider):
    """Alpaca Market Data API v2 provider (``/v2/stocks/bars``, multi-symbol, paginated).

    Credentials: ``ALPACA_API_KEY_ID`` + ``ALPACA_API_SECRET_KEY`` (``APCA_*`` names also accepted).

    Feeds:
    - ``sip`` (default): consolidated full-market volume. On the free Basic plan the most recent 15 minutes
      cannot be queried, so requests end 15 minutes ago and bars that would *look* closed but are missing
      their last minutes are trimmed. Set ``ALPACA_REALTIME=1`` with a paid SIP subscription.
    - ``iex``: real-time on the free plan, but IEX is only a small slice of market volume, so absolute volumes
      are low (relative-volume rules still compare like with like).

    Intraday bars include extended hours on Alpaca; they are filtered to the regular session. 1h bars are
    built from 30-minute bars so they are 09:30-anchored like Yahoo/TradingView session hours.
    """

    name = "alpaca"
    batch_size = 50
    DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
    _TF = {"15m": "15Min", "1h": "30Min", "1d": "1Day", "1w": "1Day"}

    def __init__(
        self,
        cache_dir: Path,
        rate_limiter: Optional[RateLimiter] = None,
        max_retries: int = 4,
        retry_base_delay: float = 1.5,
        cache_format: str = "parquet",
        batch_size: Optional[int] = None,
        feed: Optional[str] = None,
        realtime: Optional[bool] = None,
        adjustment: str = "split",
        delay_minutes: int = 15,
        session: Optional[Any] = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(cache_dir, cache_format=cache_format, batch_size=batch_size)
        self.rate_limiter = rate_limiter or RateLimiter(min_interval_sec=0.05, max_per_second=8, max_per_minute=190)
        self.max_retries = max(0, int(max_retries))
        self.retry_base_delay = float(retry_base_delay)
        self.feed = (feed or os.environ.get("ALPACA_FEED", "sip")).strip().lower() or "sip"
        env_rt = os.environ.get("ALPACA_REALTIME", "").strip().lower() in ("1", "true", "yes")
        self.realtime = env_rt if realtime is None else bool(realtime)
        self.adjustment = adjustment
        self.delay_minutes = max(0, int(delay_minutes))
        self._http = session or requests.Session()
        self._sleep = sleeper
        self._key: Optional[str] = None
        self._secret: Optional[str] = None
        self._throttle_base = 0
        self._feed_fallback_done = False

    # -- credentials ---------------------------------------------------------------
    @staticmethod
    def _load_credentials() -> Tuple[str, str]:
        key = (os.environ.get("ALPACA_API_KEY_ID") or os.environ.get("APCA_API_KEY_ID") or "").strip()
        secret = (os.environ.get("ALPACA_API_SECRET_KEY") or os.environ.get("APCA_API_SECRET_KEY") or "").strip()
        missing = [n for n, v in (("ALPACA_API_KEY_ID", key), ("ALPACA_API_SECRET_KEY", secret)) if not v]
        if missing:
            raise RuntimeError(
                "Missing Alpaca credentials in environment variables: "
                + ", ".join(missing)
                + " (create free keys at https://app.alpaca.markets -> API Keys)"
            )
        return key, secret

    def _ensure_credentials(self) -> None:
        if self._key and self._secret:
            return
        self._key, self._secret = self._load_credentials()
        register_secret(self._key)
        register_secret(self._secret)
        install_secret_redaction_filter()

    def prepare(self, symbols: List[str], refresh_cache: bool = False) -> Tuple[List[str], List[str]]:
        self._ensure_credentials()
        return super().prepare(symbols, refresh_cache)

    # -- stats ---------------------------------------------------------------------
    def reset_scan_stats(self) -> None:
        super().reset_scan_stats()
        self._throttle_base = self.rate_limiter.throttle_events

    def get_scan_stats(self) -> Dict[str, int]:
        return {
            "rest_calls": self._rest_calls,
            "throttle_events": max(0, self.rate_limiter.throttle_events - self._throttle_base),
        }

    # -- data window -----------------------------------------------------------------
    @property
    def is_delayed(self) -> bool:
        return not self.realtime and self.feed == "sip"

    def _data_end(self, now: dt.datetime) -> dt.datetime:
        if not self.is_delayed:
            return now
        return now - dt.timedelta(minutes=self.delay_minutes, seconds=30)

    # -- HTTP --------------------------------------------------------------------------
    def _request(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure_credentials()
        headers = {"APCA-API-KEY-ID": self._key or "", "APCA-API-SECRET-KEY": self._secret or "", "Accept": "application/json"}
        for attempt in range(self.max_retries + 1):
            self.rate_limiter.acquire()
            self._rest_calls += 1
            try:
                resp = self._http.get(self.DATA_URL, params=params, headers=headers, timeout=30)
            except requests.RequestException as exc:
                if attempt >= self.max_retries:
                    raise RuntimeError(f"Alpaca request failed after retries: {exc}") from exc
                delay = self.retry_base_delay * (2 ** attempt)
                logger.warning("Alpaca network error (%s); retrying in %.1fs", exc, delay)
                self._sleep(delay)
                continue

            status = int(getattr(resp, "status_code", 0))
            if status == 200:
                return resp.json() or {}
            body = str(getattr(resp, "text", "") or "")[:300]
            if status == 429 or status >= 500:
                if attempt >= self.max_retries:
                    raise RuntimeError(f"Alpaca HTTP {status} persisted after {self.max_retries} retries: {body}")
                retry_after = 0.0
                try:
                    retry_after = float((getattr(resp, "headers", {}) or {}).get("Retry-After", 0) or 0)
                except (TypeError, ValueError):
                    retry_after = 0.0
                delay = max(retry_after, self.retry_base_delay * (2 ** attempt) + random.uniform(0.1, 0.5))
                logger.warning("Alpaca HTTP %d (attempt %d/%d); backing off %.1fs", status, attempt + 1, self.max_retries, delay)
                self._sleep(delay)
                continue
            if status == 401:
                raise RuntimeError("Alpaca authentication failed (HTTP 401): check ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY")
            if status == 403 and params.get("feed") == "sip" and not self._feed_fallback_done and "subscription" in body.lower():
                logger.warning("Alpaca SIP feed not permitted for this account (%s); falling back to IEX feed", body)
                self.feed = "iex"
                self._feed_fallback_done = True
                params = dict(params, feed="iex")
                continue
            raise RuntimeError(f"Alpaca bars request failed (HTTP {status}): {body}")
        raise RuntimeError("Alpaca request retries exhausted")

    @staticmethod
    def _iso_utc(ts: dt.datetime) -> str:
        return to_et(ts).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _download_batch(
        self, symbols: List[str], timeframe: str, fetch_days: int, end_dt: dt.datetime
    ) -> Dict[str, pd.DataFrame]:
        if not symbols:
            return {}
        now = now_et()
        data_end = min(to_et(end_dt), self._data_end(now))
        start_day = (data_end - dt.timedelta(days=int(fetch_days))).date()
        start = dt.datetime.combine(start_day, dt.time(0, 0), tzinfo=ET)
        params: Dict[str, Any] = {
            "symbols": ",".join(format_alpaca_symbol(s) for s in symbols),
            "timeframe": self._TF[timeframe],
            "start": self._iso_utc(start),
            "end": self._iso_utc(data_end),
            "limit": 10000,
            "adjustment": self.adjustment,
            "feed": self.feed,
            "sort": "asc",
        }
        rows: Dict[str, List[dict]] = {}
        pages = 0
        while True:
            payload = self._request(params)
            pages += 1
            for sym, bars in (payload.get("bars") or {}).items():
                if bars:
                    rows.setdefault(normalize_us_symbol(sym), []).extend(bars)
            token = payload.get("next_page_token")
            if not token or pages > 2000:
                break
            params = dict(params, page_token=token, feed=self.feed)

        out: Dict[str, pd.DataFrame] = {}
        for sym, bars in rows.items():
            frame = pd.DataFrame(bars)
            if frame.empty or "t" not in frame.columns:
                continue
            frame = frame.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
            frame.index = pd.DatetimeIndex(pd.to_datetime(frame["t"], utc=True), name="timestamp")
            frame = frame[["open", "high", "low", "close", "volume"]]
            if timeframe in ("15m", "1h"):
                norm = normalize_ohlcv_df(frame, "15m")
                norm, _ = sanitize_candles(norm, "15m")
                if timeframe == "1h":
                    norm = resample_to_session_hours(norm)
            else:
                norm = normalize_ohlcv_df(frame, "1d")
                if timeframe == "1w":
                    norm = resample_daily_to_weekly(norm)
            if self.is_delayed:
                norm = self._trim_delayed(norm, timeframe, data_end, now)
            if norm is not None and not norm.empty:
                out[sym] = norm
        return out

    @staticmethod
    def _trim_delayed(df: pd.DataFrame, timeframe: str, data_end: dt.datetime, now: dt.datetime) -> pd.DataFrame:
        """Drop bars that ended after the delayed data horizon but before ``now``: they are missing their final
        minutes yet would be treated as closed. Bars still forming per the clock (end > now) are kept."""
        if df is None or df.empty:
            return df
        ends = bar_end_times(df.index, timeframe)
        keep = np.array([(e <= data_end) or (e > now) for e in ends], dtype=bool)
        return df.loc[keep].copy() if not keep.all() else df

    def _finalize_live(self, df: pd.DataFrame, timeframe: str, now: dt.datetime) -> pd.DataFrame:
        if not self.is_delayed:
            return df
        return self._trim_delayed(df, timeframe, self._data_end(now), now)
