"""Synthetic unit tests for the US tight-coil screener: rules, NYSE session logic, providers, caching, and exports."""

from __future__ import annotations

import copy
import datetime as dt
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pytest

from providers import (
    ET,
    AlpacaProvider,
    CandleDiskCache,
    MarketDataProvider,
    RateLimiter,
    YFinanceProvider,
    is_trading_day,
    last_session_close,
    merge_candles,
    nyse_early_closes,
    nyse_holidays,
    resample_to_session_hours,
    sanitize_candles,
    session_bar_starts,
    split_date_ranges,
    validate_candles,
)
from dashboard import (
    backtest_summary_to_dataframe,
    build_chart_figure,
    build_lightweight_chart_payload,
    coiling_watchlist_to_dataframe,
    compute_pivot_levels,
    evals_to_dataframe,
    near_misses_to_dataframe,
    resolve_universe,
)
from screener import (
    CONFIG,
    append_signals_log,
    bar_close_dt,
    check_liquidity,
    is_market_open,
    load_symbols_file,
    classify_missing_today_bars,
    compute_same_tod_rvol,
    drop_open_bar,
    evaluate_latest_bar,
    format_scan_report,
    make_cli_progress_bar,
    run_backtest_suite,
    run_parameter_sweep,
    run_scan_once,
)


def _make_timestamps(n: int, freq: str = "15min", start: str = "2026-10-01 09:30") -> pd.DatetimeIndex:
    if freq == "1d":
        return pd.bdate_range(start="2025-11-03", periods=n, tz=ET)
    # Build valid US regular-session 15m bars (26 bars/day 09:30..15:45; NYSE holidays/early closes respected)
    bars: List[pd.Timestamp] = []
    cur_date = pd.Timestamp(start).date()
    while len(bars) < n:
        for t in session_bar_starts(cur_date, "15m"):
            if len(bars) >= n:
                break
            bars.append(pd.Timestamp(t))
        cur_date += dt.timedelta(days=1)
    return pd.DatetimeIndex(bars, name="timestamp")


def _make_coiled_breakout_df(
    n_trend: int = 230,
    coil_bars: int = 12,
    loose_coil: bool = False,
) -> pd.DataFrame:
    """Create a synthetic 15m OHLCV series with established uptrend, coil, and breakout."""
    total = n_trend + coil_bars + 1
    idx = _make_timestamps(total, freq="15min")

    opens = np.zeros(total)
    highs = np.zeros(total)
    lows = np.zeros(total)
    closes = np.zeros(total)
    volumes = np.full(total, 10000.0)

    # Strong steady uptrend with moderate volatility (~1.0% bar range)
    price = 100.0
    for i in range(n_trend):
        step = 0.25 if i < n_trend - 1 else 0.10
        o = price
        c = price + step
        # Larger swings across the baseline 30 bars + ATR warmup so ATR(14) starts high
        swing = 2.8 if i >= n_trend - 55 else 0.7
        h = max(o, c) + swing
        l = min(o, c) - swing
        opens[i], highs[i], lows[i], closes[i] = o, h, l, c
        price = c

    # Coil: K bars under resistance
    res_level = price + 0.40
    for j in range(coil_bars):
        i = n_trend + j
        if not loose_coil:
            # Very tight coil (< 0.5% width) hugging EMAs with flat top near res_level
            o = price - 0.05 + (0.04 if j % 2 == 0 else -0.02)
            c = price + 0.05
            h = res_level - 0.02 if j % 2 == 0 else res_level - 0.05
            l = price - 0.15
            volumes[i] = 6000.0
        else:
            # Loose choppy coil (> 3% width and wide volatile bars)
            swing = 3.5 if j % 2 == 0 else -3.2
            o = price
            c = price + swing * 0.4
            h = price + 4.5
            l = price - 4.5
            volumes[i] = 12000.0
        opens[i], highs[i], lows[i], closes[i] = o, h, l, c

    # Breakout bar: closes above res_level and previous 40-bar highs, near high, within 3% of EMA21
    i = total - 1
    prev_40_high = float(np.max(highs[i - 40 : i]))
    bo_open = price
    bo_low = price - 0.10
    bo_close = prev_40_high + 1.20
    bo_high = bo_close + 0.10
    opens[i], highs[i], lows[i], closes[i] = bo_open, bo_high, bo_low, bo_close
    volumes[i] = 25000.0

    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=idx,
    )


def test_coiled_breakout_passes() -> None:
    df = _make_coiled_breakout_df(loose_coil=False)
    ev = evaluate_latest_bar(df, symbol="TEST", timeframe="15m", cfg=CONFIG, closed_only=False)
    assert ev is not None
    assert ev.passed_required, f"Expected pass, failed: {ev.failed_rules}, details={ev.rule_details}"
    assert ev.failed_rules == []
    assert ev.quality_score >= 2
    assert ev.bonuses["flat_top"] is True
    assert ev.bonuses["expansion"] is True


def test_loose_choppy_breakout_fails_coil_rules() -> None:
    df = _make_coiled_breakout_df(loose_coil=True)
    ev = evaluate_latest_bar(df, symbol="CHOP", timeframe="15m", cfg=CONFIG, closed_only=False)
    assert ev is not None
    assert not ev.passed_required
    assert "coil_range" in ev.failed_rules
    assert "coil_contraction" in ev.failed_rules


def test_downtrend_and_flat_fail() -> None:
    idx = _make_timestamps(250, freq="15min")

    # Downtrend
    down_close = np.linspace(300.0, 150.0, 250)
    df_down = pd.DataFrame(
        {
            "open": down_close + 0.5,
            "high": down_close + 1.0,
            "low": down_close - 1.0,
            "close": down_close,
            "volume": np.full(250, 1000.0),
        },
        index=idx,
    )
    ev_down = evaluate_latest_bar(df_down, symbol="DOWN", timeframe="15m", cfg=CONFIG)
    assert ev_down is not None
    assert not ev_down.passed_required
    assert "trend" in ev_down.failed_rules
    assert "emas_rising" in ev_down.failed_rules

    # Flat series
    flat_close = np.full(250, 100.0)
    df_flat = pd.DataFrame(
        {
            "open": flat_close,
            "high": flat_close + 0.5,
            "low": flat_close - 0.5,
            "close": flat_close,
            "volume": np.full(250, 1000.0),
        },
        index=idx,
    )
    ev_flat = evaluate_latest_bar(df_flat, symbol="FLAT", timeframe="15m", cfg=CONFIG)
    assert ev_flat is not None
    assert not ev_flat.passed_required
    assert "trend" in ev_flat.failed_rules
    assert "breakout" in ev_flat.failed_rules


def test_too_little_data_returns_none() -> None:
    df = _make_coiled_breakout_df(n_trend=100, coil_bars=12)
    assert len(df) < CONFIG["min_bars"]
    ev = evaluate_latest_bar(df, symbol="SHORT", timeframe="15m", cfg=CONFIG)
    assert ev is None


def test_drop_open_bar_15m_1h_1530_1d_and_early_close() -> None:
    # 15m: bar at 13:15 is open at 13:20, closed at 13:30
    idx_15 = pd.DatetimeIndex([pd.Timestamp("2026-12-02 13:00", tz=ET), pd.Timestamp("2026-12-02 13:15", tz=ET)])
    df_15 = pd.DataFrame({"open": [1, 2], "high": [2, 3], "low": [1, 2], "close": [2, 3], "volume": [10, 10]}, index=idx_15)
    assert len(drop_open_bar(df_15, "15m", now=dt.datetime(2026, 12, 2, 13, 20, tzinfo=ET))) == 1
    assert len(drop_open_bar(df_15, "15m", now=dt.datetime(2026, 12, 2, 13, 30, tzinfo=ET))) == 2

    # 1h: regular 14:30 bar and the short 15:30-16:00 closing bar
    idx_1h = pd.DatetimeIndex([pd.Timestamp("2026-12-02 14:30", tz=ET), pd.Timestamp("2026-12-02 15:30", tz=ET)])
    df_1h = pd.DataFrame({"open": [1, 2], "high": [2, 3], "low": [1, 2], "close": [2, 3], "volume": [10, 10]}, index=idx_1h)
    assert len(drop_open_bar(df_1h, "1h", now=dt.datetime(2026, 12, 2, 15, 45, tzinfo=ET))) == 1
    assert len(drop_open_bar(df_1h, "1h", now=dt.datetime(2026, 12, 2, 16, 0, tzinfo=ET))) == 2

    # 1d: daily bar before and after the 16:00 close
    idx_1d = pd.DatetimeIndex([pd.Timestamp("2026-12-01", tz=ET), pd.Timestamp("2026-12-02", tz=ET)])
    df_1d = pd.DataFrame({"open": [1, 2], "high": [2, 3], "low": [1, 2], "close": [2, 3], "volume": [10, 10]}, index=idx_1d)
    assert len(drop_open_bar(df_1d, "1d", now=dt.datetime(2026, 12, 2, 15, 59, tzinfo=ET))) == 1
    assert len(drop_open_bar(df_1d, "1d", now=dt.datetime(2026, 12, 2, 16, 0, tzinfo=ET))) == 2

    # Early close (Christmas Eve 2026 closes 13:00): daily and 12:30 hourly bars close at 13:00
    assert bar_close_dt(pd.Timestamp("2026-12-24", tz=ET), "1d") == dt.datetime(2026, 12, 24, 13, 0, tzinfo=ET)
    assert bar_close_dt(pd.Timestamp("2026-12-24 12:30", tz=ET), "1h") == dt.datetime(2026, 12, 24, 13, 0, tzinfo=ET)
    # Weekly bar closes on the last session of the week (Friday Apr 3 2026 is Good Friday -> Thursday close)
    assert bar_close_dt(pd.Timestamp("2026-03-30", tz=ET), "1w") == dt.datetime(2026, 4, 2, 16, 0, tzinfo=ET)


def test_cache_merging_replaces_forming_and_appends(tmp_path: Path) -> None:
    cache = CandleDiskCache(tmp_path, fmt="csv")
    idx1 = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-12-02 09:30", tz=ET),
            pd.Timestamp("2026-12-02 09:45", tz=ET),
        ]
    )
    df1 = pd.DataFrame(
        {"open": [100.0, 101.0], "high": [102.0, 103.0], "low": [99.0, 100.5], "close": [101.0, 101.5], "volume": [100, 50]},
        index=idx1,
    )
    cache.save("NVDA", "15m", df1)

    idx2 = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-12-02 09:45", tz=ET),  # updated forming bar
            pd.Timestamp("2026-12-02 10:00", tz=ET),  # newly appended bar
        ]
    )
    df2 = pd.DataFrame(
        {"open": [101.0, 104.0], "high": [104.5, 106.0], "low": [100.5, 103.5], "close": [104.0, 105.5], "volume": [220, 180]},
        index=idx2,
    )
    loaded = cache.load("NVDA", "15m")
    merged = merge_candles(loaded, df2, "15m")
    assert len(merged) == 3
    assert merged.loc[pd.Timestamp("2026-12-02 09:45", tz=ET), "close"] == pytest.approx(104.0)
    assert merged.loc[pd.Timestamp("2026-12-02 09:45", tz=ET), "volume"] == pytest.approx(220.0)
    assert merged.loc[pd.Timestamp("2026-12-02 10:00", tz=ET), "close"] == pytest.approx(105.5)


def test_split_date_ranges_for_long_history() -> None:
    start = dt.datetime(2025, 1, 1, 9, 30, tzinfo=ET)
    end = dt.datetime(2026, 6, 15, 16, 0, tzinfo=ET)
    chunks = split_date_ranges(start, end, max_days=200)
    assert len(chunks) == 3
    assert chunks[0][0] == start
    assert chunks[-1][1] == end
    for c_start, c_end in chunks:
        assert c_start <= c_end
        assert (c_end - c_start) <= dt.timedelta(days=200)
    for i in range(len(chunks) - 1):
        assert chunks[i][1] < chunks[i + 1][0]


def test_rate_limiter_throttles_with_fake_clock() -> None:

    sleeps: List[float] = []
    fake_now = [0.0]

    def fake_clock() -> float:
        return fake_now[0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        fake_now[0] += sec

    limiter = RateLimiter(min_interval_sec=0.5, max_per_second=2, max_per_minute=10, clock=fake_clock, sleeper=fake_sleep)
    limiter.acquire()
    limiter.acquire()
    limiter.acquire()
    assert len(sleeps) >= 2
    assert sum(sleeps) >= 1.0



def test_validate_candles_catches_irregular_data() -> None:
    idx = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-12-02 09:30", tz=ET),
            pd.Timestamp("2026-12-02 11:30", tz=ET),  # skipped 10:30!
        ]
    )
    df = pd.DataFrame(
        {"open": [100.0, 101.0], "high": [102.0, 103.0], "low": [99.0, 100.0], "close": [101.0, 102.0], "volume": [10, 10]},
        index=idx,
    )
    ok, reason = validate_candles(df, "1h", check_intra_session_gaps=True)
    assert not ok
    assert "gap" in reason


def test_dashboard_helpers_and_chart_builder() -> None:
    df_pass = _make_coiled_breakout_df(loose_coil=False)
    ev_pass = evaluate_latest_bar(df_pass, symbol="TESTPASS", timeframe="15m", cfg=CONFIG)
    assert ev_pass is not None

    df_fail = _make_coiled_breakout_df(loose_coil=True)
    ev_fail = evaluate_latest_bar(df_fail, symbol="TESTFAIL", timeframe="15m", cfg=CONFIG)
    assert ev_fail is not None

    pass_df = evals_to_dataframe([ev_pass, ev_fail])
    assert list(pass_df["Symbol"]) == ["TESTPASS"]

    near_df = near_misses_to_dataframe([ev_pass, ev_fail])
    assert isinstance(near_df, pd.DataFrame)

    fig = build_chart_figure(df_pass, symbol="TESTPASS", timeframe="15m", cfg=CONFIG, ev=ev_pass)
    assert len(fig.data) >= 6  # Candlestick + 4 EMAs + Volume (+ Vol Avg20)

    custom = resolve_universe("Custom List", custom_text="aapl, BRK-B\n# comment\nmsft\nAAPL")
    assert custom == ["AAPL", "BRK.B", "MSFT"]


def test_progress_bar_and_60d_backtest_report() -> None:
    import io
    from providers import MarketDataProvider

    # Verify CLI percentage progress bar output
    buf = io.StringIO()
    cb = make_cli_progress_bar("Scanning", stream=buf)
    cb(1, 4, "HAL")
    cb(2, 4, "TRENT")
    cb(4, 4, "DIVISLAB")
    txt = buf.getvalue()
    assert " 25% (1/4)" in txt
    assert " 50% (2/4)" in txt
    assert "100% (4/4)" in txt

    # Mock provider for run_scan_once progress + 60-day backtest suite
    df_15m = _make_coiled_breakout_df(n_trend=350, coil_bars=12)
    # Build 400 daily bars up to today so the 60-day window has signals after EMA200 warmup
    end_d = dt.datetime.now(ET).date()
    idx_1d = pd.bdate_range(end=pd.Timestamp(end_d, tz=ET), periods=400)
    closes = np.linspace(100.0, 260.0, 400)
    df_1d = pd.DataFrame(
        {
            "open": closes - 0.5,
            "high": closes + 0.8,
            "low": closes - 0.8,
            "close": closes,
            "volume": np.full(400, 10000.0),
        },
        index=idx_1d,
    )

    class MockProvider(MarketDataProvider):
        name = "mock"

        def prepare(self, symbols, refresh_cache=False):
            return symbols, []

        def fetch_ohlcv(self, symbol, timeframe, lookback_days, refresh_cache=False, asof=None):
            if timeframe == "1d":
                return df_1d.copy()
            return df_15m.copy()

    prov = MockProvider()
    scan_steps: List[tuple] = []
    run_scan_once(
        prov,
        symbols=["HAL", "TRENT"],
        timeframes=["15m"],
        cfg=CONFIG,
        progress_callback=lambda d, t, s: scan_steps.append((d, t, s)),
    )
    assert scan_steps == [(1, 2, "HAL"), (2, 2, "TRENT")]

    bt_steps: List[tuple] = []
    report_txt, structured = run_backtest_suite(
        prov,
        symbols=["HAL"],
        cfg=CONFIG,
        include_60d=True,
        progress_callback=lambda d, t, lbl: bt_steps.append((d, t, lbl)),
    )
    assert "Full History" in report_txt
    assert "Last 60 Days Report" in report_txt
    assert "full" in structured and "60d" in structured
    assert bt_steps[-1][0] == bt_steps[-1][1]
    df_60 = backtest_summary_to_dataframe(structured["60d"])
    assert not df_60.empty
    assert "1d" in set(df_60["Timeframe"])


def test_fresh_breakout_rejects_already_broken_out_continuation() -> None:
    df_day1 = _make_coiled_breakout_df(loose_coil=False)
    ev1 = evaluate_latest_bar(df_day1, symbol="FRESH", timeframe="15m", cfg=CONFIG)
    assert ev1 is not None and ev1.passed_required

    # Append a follow-through bar making another new high -> should fail fresh_breakout
    last_ts = df_day1.index[-1]
    next_ts = last_ts + dt.timedelta(minutes=15)
    prev_c = float(df_day1["close"].iloc[-1])
    follow_row = pd.DataFrame(
        {
            "open": [prev_c],
            "high": [prev_c + 1.0],
            "low": [prev_c - 0.1],
            "close": [prev_c + 0.9],
            "volume": [20000.0],
        },
        index=pd.DatetimeIndex([next_ts], name="timestamp"),
    )
    df_day2 = pd.concat([df_day1, follow_row])
    ev2 = evaluate_latest_bar(df_day2, symbol="FRESH", timeframe="15m", cfg=CONFIG)
    assert ev2 is not None
    assert not ev2.passed_required
    assert "fresh_breakout" in ev2.failed_rules


def test_wedge_coil_breakout_passes() -> None:
    # Build a synthetic uptrend + 10-bar converging wedge (lower highs, higher lows, contracting range) + breakout
    n_trend = 225
    n_wedge = 10
    total = n_trend + n_wedge + 1
    idx = _make_timestamps(total, freq="1d")

    opens = np.zeros(total)
    highs = np.zeros(total)
    lows = np.zeros(total)
    closes = np.zeros(total)
    volumes = np.full(total, 10000.0)

    price = 100.0
    for i in range(n_trend):
        c = price + 0.5
        opens[i], highs[i], lows[i], closes[i] = price, c + 1.0, price - 1.0, c
        price = c

    # Flagpole peak at first bar of wedge, then converging lower highs & higher lows
    for j in range(n_wedge):
        i = n_trend + j
        hi = price + 8.0 - j * 0.65
        lo = price - 3.0 + j * 0.25
        mid = (hi + lo) / 2.0
        opens[i], highs[i], lows[i], closes[i] = mid - 0.3, hi, lo, mid + 0.2

    # Breakout bar closes above descending upper trendline and previous high, but still below flagpole peak
    i = total - 1
    bo_c = price + 3.5
    opens[i], highs[i], lows[i], closes[i] = price, bo_c + 0.3, price - 0.2, bo_c

    df_wedge = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=idx,
    )
    ev = evaluate_latest_bar(df_wedge, symbol="WEDGE", timeframe="1d", cfg=CONFIG)
    assert ev is not None
    assert ev.passed_required, f"Expected wedge pass, failed: {ev.failed_rules}, details={ev.rule_details}"
    assert ev.setup_type == "wedge"
    assert ev.wedge_coords is not None


def test_lightweight_charts_payload_and_watchlist() -> None:
    df_15m = _make_coiled_breakout_df(loose_coil=False)
    ev = evaluate_latest_bar(df_15m, symbol="HAL", timeframe="15m", cfg=CONFIG)
    assert ev is not None

    payload = build_lightweight_chart_payload(df_15m, symbol="HAL", timeframe="15m", cfg=CONFIG, ev=ev)
    assert len(payload) == 2
    price_pane, vol_pane = payload[0], payload[1]
    assert price_pane["series"][0]["type"] == "Candlestick"
    assert isinstance(price_pane["series"][0]["data"][0]["time"], int)
    assert vol_pane["series"][0]["type"] == "Histogram"
    assert len(price_pane["series"]) >= 7  # Candlestick + 4 EMAs + Coil High/Low + Trigger

    watch_df = coiling_watchlist_to_dataframe([ev])
    assert isinstance(watch_df, pd.DataFrame)


def test_pivot_points_and_chart_overlays() -> None:
    # Two sessions: day 1 H=110, L=90, C=100 -> P=100, R1=110, S1=90, R2=120, S2=80
    idx = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-12-01 09:30", tz=ET),
            pd.Timestamp("2026-12-01 10:30", tz=ET),
            pd.Timestamp("2026-12-02 09:30", tz=ET),
        ]
    )
    df = pd.DataFrame(
        {
            "open": [95.0, 102.0, 101.0],
            "high": [110.0, 105.0, 104.0],
            "low": [90.0, 98.0, 99.0],
            "close": [102.0, 100.0, 103.0],
            "volume": [1000.0, 1200.0, 900.0],
        },
        index=idx,
    )
    piv = compute_pivot_levels(df, "1h", pivot_mode="Auto")
    assert piv is not None
    assert piv["mode"] == "Daily"
    assert piv["P"] == pytest.approx(100.0)
    assert piv["R1"] == pytest.approx(110.0)
    assert piv["S1"] == pytest.approx(90.0)
    assert piv["R2"] == pytest.approx(120.0)
    assert piv["S2"] == pytest.approx(80.0)
    assert compute_pivot_levels(df, "1h", pivot_mode="Off") is None

    tv_with = build_lightweight_chart_payload(df, "TEST", "1h", CONFIG, pivot_mode="Auto")
    tv_off = build_lightweight_chart_payload(df, "TEST", "1h", CONFIG, pivot_mode="Off")
    assert len(tv_with[0]["series"]) == len(tv_off[0]["series"]) + 5

    fig_with = build_chart_figure(df, "TEST", "1h", CONFIG, pivot_mode="Auto")
    fig_off = build_chart_figure(df, "TEST", "1h", CONFIG, pivot_mode="Off")
    assert len(fig_with.data) == len(fig_off.data) + 5


def test_yfinance_batch_download_chunks_and_warms_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import providers as prov_mod
    import yfinance as yf

    now = dt.datetime(2026, 12, 3, 16, 10, tzinfo=ET)
    monkeypatch.setattr(prov_mod, "now_et", lambda: now)

    days = pd.bdate_range("2026-11-02", "2026-12-03", tz=ET)
    syms = ["AAPL", "MSFT", "BRK.B"]
    download_calls: List[Any] = []

    def fake_download(tickers: Any, **kwargs: Any) -> pd.DataFrame:
        download_calls.append((tickers, kwargs.get("group_by"), kwargs.get("threads")))
        cols = pd.MultiIndex.from_product([["AAPL", "MSFT", "BRK-B"], ["Open", "High", "Low", "Close", "Volume"]])
        data = np.tile([100.0, 102.0, 99.0, 101.0, 5000.0], (len(days), len(syms)))
        return pd.DataFrame(data, index=days, columns=cols)

    monkeypatch.setattr(yf, "download", fake_download)
    yprov = YFinanceProvider(cache_dir=tmp_path, batch_size=40)
    yprov.prefetch_scan(syms, ["1d"], {"1d": 60})
    assert len(download_calls) == 1
    assert download_calls[0][0] == ["AAPL", "MSFT", "BRK-B"]  # class shares use Yahoo's dash form
    assert download_calls[0][1] == "ticker"
    assert download_calls[0][2] is True

    # Subsequent fetch_ohlcv reads warmed disk cache with 0 extra yf.download calls
    for s in syms:
        df = yprov.fetch_ohlcv(s, "1d", lookback_days=60)
        assert not df.empty
    assert len(download_calls) == 1


def test_holiday_detection_distinguishes_errors_from_holidays(tmp_path: Path) -> None:
    assert classify_missing_today_bars({"fetch_successes": 50, "fetch_errors": 0}, saw_today=False) == "holiday"
    assert classify_missing_today_bars({"fetch_successes": 2, "fetch_errors": 48}, saw_today=False) == "error"
    assert classify_missing_today_bars({"fetch_successes": 0, "fetch_errors": 5}, saw_today=False) == "error"
    assert classify_missing_today_bars({"fetch_successes": 10, "fetch_errors": 0}, saw_today=True) == "ok"

    class FailingProvider(MarketDataProvider):
        name = "failing"

        def prepare(self, symbols: List[str], refresh_cache: bool = False) -> Tuple[List[str], List[str]]:
            return symbols, []

        def fetch_ohlcv(self, symbol: str, timeframe: str, lookback_days: int, refresh_cache: bool = False, asof=None):
            raise RuntimeError("session expired boom")

    stats: Dict[str, Any] = {}
    _, _, _, _, saw_today = run_scan_once(
        FailingProvider(),
        symbols=["HAL", "TCS"],
        timeframes=["15m"],
        cfg=CONFIG,
        stats_out=stats,
    )
    assert stats["fetch_errors"] == 2
    assert stats["fetch_successes"] == 0
    assert "session expired boom" in (stats["first_fetch_error"] or "")
    assert classify_missing_today_bars(stats, saw_today) == "error"


def test_signals_log_confirmation_and_faded_transitions(tmp_path: Path) -> None:
    import csv as csv_mod

    df = _make_coiled_breakout_df(loose_coil=False)
    bar_ts = df.index[-1]
    forming_now = bar_ts.to_pydatetime() + dt.timedelta(minutes=5)
    closed_now = bar_ts.to_pydatetime() + dt.timedelta(minutes=20)

    ev_forming = evaluate_latest_bar(df, symbol="HAL", timeframe="15m", cfg=CONFIG, now=forming_now)
    assert ev_forming is not None and ev_forming.passed_required and ev_forming.is_forming
    ev_forming.is_new = True

    ev_fade = evaluate_latest_bar(df, symbol="TCS", timeframe="15m", cfg=CONFIG, now=forming_now)
    assert ev_fade is not None and ev_fade.passed_required and ev_fade.is_forming
    ev_fade.is_new = True

    csv_path = tmp_path / "signals_log.csv"
    recorded: set = set()
    append_signals_log(csv_path, [ev_forming, ev_fade], recorded_keys=recorded, scan_ts=forming_now, cfg=CONFIG)

    with csv_path.open("r", encoding="utf-8") as fh:
        rows = list(csv_mod.DictReader(fh))
    assert len(rows) == 2
    assert all(r["confirmed"] == "False" for r in rows)

    # Bar closes: HAL still passes -> True; TCS pulled back -> faded
    ev_hal_closed = evaluate_latest_bar(df, symbol="HAL", timeframe="15m", cfg=CONFIG, now=closed_now)
    assert ev_hal_closed is not None and ev_hal_closed.passed_required and not ev_hal_closed.is_forming

    df_fade = df.copy()
    df_fade.iloc[-1, df_fade.columns.get_loc("close")] = df_fade.iloc[-2]["close"] * 0.98  # failed close
    ev_tcs_faded = evaluate_latest_bar(df_fade, symbol="TCS", timeframe="15m", cfg=CONFIG, now=closed_now)
    assert ev_tcs_faded is not None and not ev_tcs_faded.passed_required

    transitions = append_signals_log(
        csv_path,
        [ev_hal_closed],
        recorded_keys=recorded,
        scan_ts=closed_now,
        cfg=CONFIG,
        all_evals=[ev_hal_closed, ev_tcs_faded],
    )
    assert len(transitions["confirmed"]) == 1 and transitions["confirmed"][0]["symbol"] == "HAL"
    assert len(transitions["faded"]) == 1 and transitions["faded"][0]["symbol"] == "TCS"

    with csv_path.open("r", encoding="utf-8") as fh:
        rows_after = {r["symbol"]: r for r in csv_mod.DictReader(fh)}
    assert rows_after["HAL"]["confirmed"] == "True"
    assert rows_after["TCS"]["confirmed"] == "faded"


def test_tod_rvol_used_on_forming_bars_and_reported(tmp_path: Path) -> None:
    df = _make_coiled_breakout_df(loose_coil=False)
    bar_ts = df.index[-1]
    # Make today's cumulative 15m volume through bar_ts.time() 3x higher than previous sessions
    df_rvol = df.copy()
    mask_prev = df_rvol.index.date < bar_ts.date()
    mask_today = df_rvol.index.date == bar_ts.date()
    df_rvol.loc[mask_prev, "volume"] = 100.0
    df_rvol.loc[mask_today, "volume"] = 300.0
    # Make the single forming bar's volume smaller than vol_avg20 * 1.5 so raw VolX <= 1.5 while cumulative RVol ~ 3.0!
    df_rvol.iloc[-1, df_rvol.columns.get_loc("volume")] = 50.0

    forming_now = bar_ts.to_pydatetime() + dt.timedelta(minutes=5)
    rvol = compute_same_tod_rvol(df_rvol, bar_ts, sessions=20)
    assert rvol is not None and rvol > 2.0

    ev = evaluate_latest_bar(df_rvol, symbol="HAL", timeframe="15m", cfg=CONFIG, now=forming_now, require_volume=True)
    assert ev is not None
    assert ev.vol_ratio < 1.5  # raw VolX is low
    assert ev.rvol_ratio is not None and ev.rvol_ratio > 2.0
    assert ev.passed_required  # passed via time-of-day RVol!
    assert "RVol" in ev.rule_details["volume"]

    report = format_scan_report({"15m": [ev]}, timeframes=["15m"], cfg=CONFIG)
    assert "VolX" in report and "RVol" in report


def test_parameter_sweep_keeps_config_and_splits_halves() -> None:
    # Verify existing CONFIG thresholds were NOT altered
    assert CONFIG["contraction_ratio_max"] == 1.05
    assert CONFIG["timeframes"]["1h"]["coil_max_range_pct"] == 3.5
    assert CONFIG["timeframes"]["15m"]["coil_max_range_pct"] == 1.5

    class MockSweepProvider(MarketDataProvider):
        name = "mock_sweep"

        def prepare(self, symbols: List[str], refresh_cache: bool = False) -> Tuple[List[str], List[str]]:
            return symbols, []

        def fetch_ohlcv(self, symbol: str, timeframe: str, lookback_days: int, refresh_cache: bool = False, asof=None):
            base = _make_coiled_breakout_df(n_trend=350, loose_coil=False)
            tail_idx = _make_timestamps(len(base) + 10, freq="15min", start="2026-10-01 09:30")[-10:]
            last_c = float(base["close"].iloc[-1])
            tail_df = pd.DataFrame(
                {
                    "open": [last_c + i * 0.5 for i in range(10)],
                    "high": [last_c + i * 0.5 + 1.0 for i in range(10)],
                    "low": [last_c + i * 0.5 - 0.5 for i in range(10)],
                    "close": [last_c + (i + 1) * 0.5 for i in range(10)],
                    "volume": [1000.0] * 10,
                },
                index=tail_idx,
            )
            return pd.concat([base, tail_df])

    report, structured = run_parameter_sweep(MockSweepProvider(), symbols=["HAL"], timeframes=["15m"])
    assert "First-Half vs Second-Half Split" in report
    assert "H1_N" in report and "H2_N" in report
    assert "15m" in structured and len(structured["15m"]) == 4 * 3  # 4 contraction_ratios x 3 15m widths


def test_backtest_next_open_cost_dedup_ci_spy_and_overnight_gap_split() -> None:
    from screener import _compute_forward_frame

    # 1. Entry mode next_open vs close + cost_bps + ExclGap across overnight gap
    idx = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-12-01 15:30", tz=ET),
            pd.Timestamp("2026-12-01 15:45", tz=ET),
            pd.Timestamp("2026-12-02 09:30", tz=ET),  # +10% overnight gap from Dec 1 15:45 close!
            pd.Timestamp("2026-12-02 09:45", tz=ET),
        ]
    )
    df_gap = pd.DataFrame(
        {
            "open": [100.0, 100.0, 110.0, 112.0],
            "high": [101.0, 101.0, 113.0, 115.0],
            "low": [99.0, 99.0, 109.0, 111.0],
            "close": [100.0, 100.0, 112.0, 114.0],
            "volume": [1000.0] * 4,
        },
        index=idx,
    )
    fwd_open = _compute_forward_frame(df_gap, "15m", horizons=(1, 2), entry_mode="next_open", cost_bps=10.0)
    fwd_close = _compute_forward_frame(df_gap, "15m", horizons=(1, 2), entry_mode="close", cost_bps=0.0)
    # Signal at idx=1 (Dec 1 15:45 close=100, open[2]=110 -> close[2]=112 -> +1.818% - 0.10% = +1.718%)
    assert fwd_open["ret_1"].iloc[1] == pytest.approx(((112.0 - 110.0) / 110.0 * 100.0) - 0.10, abs=1e-4)
    # Close entry includes overnight gap (+12.0% gross) while ExclGap isolates intraday move (+1.818%)
    assert fwd_close["ret_1"].iloc[1] == pytest.approx(12.0, abs=1e-4)
    assert fwd_close["ret_excl_gap_1"].iloc[1] == pytest.approx((112.0 / 110.0 - 1.0) * 100.0, abs=1e-4)

    # 2. Dedup window, CI95, N<30 warning, survivorship warning, SPY benchmark relative return
    df_15m = _make_coiled_breakout_df(n_trend=350, coil_bars=12)
    tail_idx = _make_timestamps(len(df_15m) + 15, freq="15min", start="2026-10-01 09:30")[-15:]
    last_c = float(df_15m["close"].iloc[-1])
    tail_df = pd.DataFrame(
        {
            "open": [last_c + i * 0.4 for i in range(15)],
            "high": [last_c + i * 0.4 + 0.8 for i in range(15)],
            "low": [last_c + i * 0.4 - 0.2 for i in range(15)],
            "close": [last_c + (i + 1) * 0.4 for i in range(15)],
            "volume": [1000.0] * 15,
        },
        index=tail_idx,
    )
    full_15m = pd.concat([df_15m, tail_df])
    spy_flat = full_15m.copy()
    spy_flat[["open", "high", "low", "close"]] = 600.0  # 0% benchmark move

    class BtMockProvider(MarketDataProvider):
        name = "mock_bt"

        def prepare(self, symbols: List[str], refresh_cache: bool = False):
            return symbols, []

        def fetch_ohlcv(self, symbol: str, timeframe: str, lookback_days: int, refresh_cache: bool = False, asof=None):
            if symbol == "SPY":
                return spy_flat.copy()
            return full_15m.copy()

    report_txt, structured = run_backtest_suite(
        BtMockProvider(),
        symbols=["HAL"],
        cfg=CONFIG,
        include_60d=False,
        custom_window_days=365,
        entry_mode="next_open",
        cost_bps=25.0,
    )
    assert "survivorship bias" in report_txt.lower()
    assert "CI95=[" in report_txt
    assert "low sample" in report_txt.lower()
    assert "vsSPY=" in report_txt
    assert "ExclGap=" in report_txt
    sig_15m = structured["custom"]["timeframes"]["15m"]["variants"]["With Coil Rules"]["signal"]
    assert sig_15m["count"] <= 2  # dedup window collapsed clustered adjacent bars
    assert sig_15m["low_sample_warning"] is True


def test_dashboard_config_drift_universe_fallback_and_rvol_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dashboard import _build_runtime_config, config_differs
    import dashboard as dash_mod

    # 1. Config-drift detection
    cfg_a = _build_runtime_config("both", "range", 1.05, 0.70, False, True, 1.5, 3.5, 13.0)
    cfg_b = _build_runtime_config("wedge", "range", 0.90, 0.70, False, True, 1.5, 3.5, 13.0)
    assert config_differs(None, cfg_a) is False
    assert config_differs(cfg_a, cfg_a) is False
    assert config_differs(cfg_a, cfg_b) is True

    # 2. S&P 500 refresh failure with no cached file falls back gracefully with a clear warning
    def _boom(output_path=None, timeout=25):
        raise RuntimeError("HTTP 503")

    monkeypatch.setitem(dash_mod._UNIVERSE_SOURCES, "S&P 500", ("default_sp500_file", _boom))
    warns: List[str] = []
    fallback_syms = resolve_universe("S&P 500", universe_path=tmp_path / "missing_sp500.txt", warnings_out=warns)
    assert len(fallback_syms) > 0
    assert any("S&P 500 download failed" in w for w in warns)

    # Cached same-day file is used without hitting the network
    cached = tmp_path / "sp500_cached.txt"
    cached.write_text("# cached\nAAPL\nMSFT\nBRK-B\n", encoding="utf-8")
    assert resolve_universe("S&P 500", universe_path=cached) == ["AAPL", "MSFT", "BRK.B"]

    # 3. evals_to_dataframe & coiling_watchlist_to_dataframe include Status & RVol
    df = _make_coiled_breakout_df(loose_coil=False)
    ev = evaluate_latest_bar(df, "NVDA", "15m", CONFIG, now=df.index[-1].to_pydatetime() + dt.timedelta(minutes=5))
    assert ev is not None
    pass_df = evals_to_dataframe([ev])
    assert "Status" in pass_df.columns and "RVol" in pass_df.columns
    assert pass_df["Status"].iloc[0] == "Forming"


def test_secret_redaction_filter_masks_credentials_and_tokens(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging
    from providers import SecretRedactionFilter, install_secret_redaction_filter, register_secret

    monkeypatch.setenv("ALPACA_API_KEY_ID", "PKTESTKEYID9876")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "SECRET_ALPACA_9876abcdef")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
    register_secret("RUNTIME_TOKEN_XYZ")
    install_secret_redaction_filter()

    http_logger = logging.getLogger("urllib3")
    with caplog.at_level(logging.INFO):
        http_logger.warning(
            "headers APCA-API-KEY-ID: PKTESTKEYID9876 APCA-API-SECRET-KEY=SECRET_ALPACA_9876abcdef "
            "Authorization: Bearer eyJhbGci.payload.sig token=RUNTIME_TOKEN_XYZ "
            "https://api.telegram.org/bot123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11/sendMessage"
        )
    msg = caplog.text
    for leak in (
        "PKTESTKEYID9876",
        "SECRET_ALPACA_9876abcdef",
        "eyJhbGci.payload.sig",
        "RUNTIME_TOKEN_XYZ",
        "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
    ):
        assert leak not in msg, f"Secret leaked in log output: {leak}"
    assert "[REDACTED]" in msg

    # Verify SRI integrity attribute present on html2canvas in dashboard source
    dash_src = (Path(__file__).parent / "dashboard.py").read_text(encoding="utf-8")
    assert 'integrity="sha384-' in dash_src
    assert "time.sleep(" not in dash_src


def test_watchlist_freshness_readiness_stop_risk_coil_badge_and_confluence() -> None:
    from dashboard import compute_confluence_map

    # 1. Passing breakout populates Stop, Risk%, Coil badge (TIGHT/WIDE), DryVol, and Confluence
    df_tight = _make_coiled_breakout_df(loose_coil=False)
    ev_tight = evaluate_latest_bar(df_tight, "HAL", "15m", CONFIG)
    assert ev_tight is not None and ev_tight.passed_required
    assert ev_tight.is_tight_coil is True
    assert ev_tight.coil_low > 0 and 0 < ev_tight.risk_pct < 5.0

    # Wide breakout when require_coil=False shows WIDE badge cleanly
    df_wide = _make_coiled_breakout_df(loose_coil=True)
    cfg_wide = {
        **CONFIG,
        "timeframes": {
            **CONFIG["timeframes"],
            "15m": {**CONFIG["timeframes"]["15m"], "require_coil": False, "coil_max_range_pct": 1.0, "max_ext_ema21_pct": 5.0},
        },
    }
    ev_wide = evaluate_latest_bar(df_wide, "WIDECO", "15m", cfg_wide)
    assert ev_wide is not None and ev_wide.passed_required and ev_wide.is_tight_coil is False

    conf_map = compute_confluence_map({"15m": [ev_tight], "1h": [ev_tight]}, current_tf="15m")
    assert conf_map["HAL"] == "1h:PASS"

    df_out = evals_to_dataframe([ev_tight, ev_wide], confluence_by_sym=conf_map)
    by_sym = df_out.set_index("Symbol")
    assert by_sym.loc["HAL", "Coil"] == "TIGHT"
    assert by_sym.loc["WIDECO", "Coil"] == "WIDE"
    assert by_sym.loc["HAL", "Confluence"] == "1h:PASS"
    assert "Stop" in df_out.columns and "Risk%" in df_out.columns and "DryVol" in df_out.columns

    # 2. Watchlist setup with quiet coil volume (< baseline) gets DryVol & Readiness, while stale prior-breakout is excluded
    df_watch = _make_coiled_breakout_df(loose_coil=False).copy()
    # Lower last close just below trigger (within 2%) while keeping coil intact
    trigger_lvl = float(df_watch["high"].iloc[-41:-1].max())
    df_watch.iloc[-1, df_watch.columns.get_loc("close")] = trigger_lvl * 0.995
    df_watch.iloc[-1, df_watch.columns.get_loc("high")] = trigger_lvl * 0.998
    df_watch.iloc[-1, df_watch.columns.get_loc("low")] = trigger_lvl * 0.990
    # Lower coil volume vs baseline to test DryVol
    df_watch.iloc[-43:-13, df_watch.columns.get_loc("volume")] = 5000.0
    df_watch.iloc[-13:-1, df_watch.columns.get_loc("volume")] = 2000.0
    cfg_horiz = {**CONFIG, "breakout_mode": "horizontal"}
    ev_w = evaluate_latest_bar(df_watch, "APOL", "15m", cfg_horiz)
    assert ev_w is not None and ev_w.is_coiling_watchlist
    assert ev_w.coil_dry_vol is True
    assert ev_w.readiness_score >= 2

    watch_df = coiling_watchlist_to_dataframe([ev_w], confluence_by_sym={"APOL": "1h:WATCH"})
    assert watch_df.iloc[0]["Confluence"] == "1h:WATCH"
    assert str(watch_df.iloc[0]["Ready"]).endswith("/4")
    assert str(watch_df.iloc[0]["DryVol"]).startswith("Yes")

    # 3. Stale prior breakout inside fresh_breakout_lookback is excluded from Watchlist
    df_stale = df_watch.copy()
    df_stale.iloc[-3, df_stale.columns.get_loc("close")] = trigger_lvl * 1.01  # broke out 2 bars ago
    ev_stale = evaluate_latest_bar(df_stale, "MARICO", "15m", cfg_horiz)
    assert ev_stale is not None and ev_stale.is_fresh is False
    assert ev_stale.is_coiling_watchlist is False


def test_us_tickers_recent_ipo_3_to_n_coil_and_index_universes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import providers as prov_mod
    from providers import (
        fetch_index_symbols,
        format_alpaca_symbol,
        format_yf_ticker,
        load_bundled_universe,
        normalize_us_symbol,
        parse_index_constituents_html,
    )

    # 1. Ticker formatting: plain US tickers, Yahoo dash class shares, Alpaca dot class shares, ^indices intact
    assert format_yf_ticker("AAPL") == "AAPL"
    assert format_yf_ticker("BRK.B") == "BRK-B"
    assert format_yf_ticker("^GSPC") == "^GSPC"
    assert format_yf_ticker("SHOP.TO") == "SHOP.TO"
    assert format_alpaca_symbol("brk-b") == "BRK.B"
    assert normalize_us_symbol(" bf/b ") == "BF.B"

    # 2. Recent-IPO 1d evaluation (<210 bars, >=60 bars) + 3..N adaptive coil window
    idx_ipo = pd.bdate_range("2026-08-03", periods=86, tz=ET)
    closes = np.linspace(500.0, 900.0, 86)
    opens = closes - 3.0
    highs = closes + 5.0
    lows = closes - 5.0
    vols = np.full(86, 50000.0)
    # Two sharp bars at -10, -9 before an 8-bar tight coil (-8..-1 excluded by breakout bar)
    highs[-10] = closes[-10] + 60.0
    lows[-10] = closes[-10] - 60.0
    highs[-9] = closes[-9] + 55.0
    lows[-9] = closes[-9] - 55.0
    # Tight 7-bar coil right before breakout
    base_c = closes[-9] + 30.0
    for j in range(-8, -1):
        opens[j] = base_c - 1.0
        closes[j] = base_c + 1.0
        highs[j] = base_c + 4.0
        lows[j] = base_c - 4.0
        vols[j] = 20000.0
    # Breakout bar
    prev_hi = float(np.max(highs[-61:-1]))
    opens[-1] = base_c
    lows[-1] = base_c - 2.0
    closes[-1] = max(base_c + 15.0, prev_hi + 2.0)
    highs[-1] = closes[-1] + 2.0
    vols[-1] = 100000.0

    df_ipo = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols},
        index=idx_ipo,
    )
    ev_ipo = evaluate_latest_bar(df_ipo, "NEWIPO", "1d", CONFIG)
    assert ev_ipo is not None
    assert ev_ipo.passed_required
    assert 3 <= ev_ipo.coil_bars < 10
    assert ev_ipo.is_tight_coil is True

    # 3. Wikipedia constituents table parser (Symbol column, class shares normalized, footnotes ignored)
    rows = "".join(f"<tr><td>TK{chr(65 + i)}</td><td>Co {i}</td></tr>" for i in range(5))
    html_doc = (
        "<table><tr><th>Ticker</th><th>Note</th></tr><tr><td>X</td><td>y</td></tr></table>"
        "<table><tr><th>Symbol</th><th>Security</th></tr>"
        "<tr><td>AAPL</td><td>Apple</td></tr><tr><td>BRK.B</td><td>Berkshire</td></tr>"
        "<tr><td>BF-B</td><td>Brown-Forman</td></tr>" + rows + "</table>"
    )
    parsed = parse_index_constituents_html(html_doc, min_count=3)
    assert parsed[:3] == ["AAPL", "BRK.B", "BF.B"]
    assert len(parsed) == 8

    # 4. Live refresh failure falls back to cached file, then the bundled snapshot
    def _offline(*args: Any, **kwargs: Any) -> Any:
        raise prov_mod.requests.ConnectionError("offline")

    monkeypatch.setattr(prov_mod.requests, "get", _offline)
    cached = tmp_path / "ndx.txt"
    cached.write_text("# cached\nNVDA\nMSFT\n", encoding="utf-8")
    assert fetch_index_symbols("nasdaq100", output_path=cached) == ["NVDA", "MSFT"]
    bundled = fetch_index_symbols("sp500", output_path=tmp_path / "absent.txt")
    assert bundled == load_bundled_universe("sp500") and len(bundled) >= 480
    assert "BRK.B" in bundled and "AAPL" in bundled
    assert len(load_bundled_universe("nasdaq100")) >= 95
    with pytest.raises(ValueError):
        fetch_index_symbols("ftse100")

    # 5. Symbols file loader accepts TradingView-style prefixes / suffixes and dash class shares
    sym_file = tmp_path / "watch.txt"
    sym_file.write_text("NASDAQ:NVDA, NYSE:BRK-B\nAAPL.US  # apple\n\nnvda\n", encoding="utf-8")
    assert load_symbols_file(sym_file) == ["NVDA", "BRK.B", "AAPL"]
    # Verify sidebar remains clean (no extra sliders added)
    assert "coil_min_bars" not in (Path(__file__).parent / "dashboard.py").read_text(encoding="utf-8")


def test_export_site_generates_summary_and_charts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import export_site

    idx = pd.bdate_range("2025-10-01", periods=250, tz=ET)
    closes = np.linspace(100.0, 220.0, 250)
    opens = closes - 0.5
    highs = closes + 1.5
    lows = closes - 1.5
    vols = np.full(250, 100000.0)
    # 7-bar tight coil followed by a clean breakout
    base = 220.0
    for j in range(-8, -1):
        opens[j] = base - 0.3
        closes[j] = base + 0.3
        highs[j] = base + 0.8
        lows[j] = base - 0.8
        vols[j] = 35000.0
    prev_hi = float(np.max(highs[-61:-1]))
    opens[-1] = base
    lows[-1] = base - 0.4
    closes[-1] = max(base + 3.0, prev_hi + 1.0)
    highs[-1] = closes[-1] + 0.5
    vols[-1] = 220000.0

    df_synth = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols},
        index=idx,
    )

    class _StubProvider:
        def reset_scan_stats(self):
            pass

        def get_scan_stats(self):
            return {"rest_calls": 0, "throttle_events": 0}

        def prepare(self, symbols, refresh_cache=False):
            return list(symbols), []

        def fetch_ohlcv(self, symbol, timeframe, lookback_days=300, refresh_cache=False, asof=None):
            if timeframe == "1d" and symbol == "COILBK":
                return df_synth.copy()
            return pd.DataFrame()

    # Pre-seed stale chart file to confirm exporter prunes outdated charts
    out_dir = tmp_path / "site_data"
    stale = out_dir / "charts" / "STALECO.json"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(export_site, "now_et", lambda: idx[-1].to_pydatetime().replace(hour=16, minute=10))
    summary = export_site.run_export(
        output_dir=out_dir,
        base_dir=tmp_path,
        timeframes=("1d",),
        explicit_symbols=("COILBK",),
        provider=_StubProvider(),
        bars_to_show=60,
    )

    assert (out_dir / "summary.json").exists()
    assert not stale.exists(), "Stale chart JSON files should be pruned"
    assert summary["results"]["1d"]["breakout_count"] == 1
    assert summary["results"]["1d"]["breakouts"][0]["symbol"] == "COILBK"

    chart_file = out_dir / "charts" / "COILBK.json"
    assert chart_file.exists()
    chart_json = json.loads(chart_file.read_text(encoding="utf-8"))
    tf_1d = chart_json["timeframes"]["1d"]
    assert len(tf_1d["candles"]) == 60
    assert len(tf_1d["ema9"]) > 0
    assert tf_1d["pivots"] is not None
    assert tf_1d["coil_box"] is not None
    assert tf_1d["eval"]["passed_required"] is True


def test_phase1_volume_consistency_signals_dedup_and_summary_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import csv
    import export_site

    # 1. Volume rule consistency: optional volume failure uses WARN (optional), never FAIL unless require_volume=True
    df_bk = _make_coiled_breakout_df(n_trend=230, coil_bars=12)
    df_bk.iloc[-1, df_bk.columns.get_loc("volume")] = float(df_bk["volume"].iloc[-20:-1].mean() * 0.5)
    ev_opt = evaluate_latest_bar(df_bk, "VOLOPT", "15m", CONFIG, require_volume=False)
    assert ev_opt is not None
    assert ev_opt.passed_required is True
    assert "volume" not in ev_opt.failed_rules
    assert ev_opt.rule_details["volume"].startswith("WARN (optional)")

    ev_req = evaluate_latest_bar(df_bk, "VOLREQ", "15m", CONFIG, require_volume=True)
    assert ev_req is not None
    assert ev_req.passed_required is False
    assert "volume" in ev_req.failed_rules
    assert ev_req.rule_details["volume"].startswith("FAIL")

    # 2. signals_log.csv deduplicates existing duplicate rows on load + prevents re-appending
    log_csv = tmp_path / "signals_log.csv"
    log_csv.write_text(
        "timestamp,timeframe,symbol,close,confirmed\n"
        "2026-12-03 00:00:00-0500,1d,NVDA,182.55,True\n"
        "2026-12-03 00:00:00-0500,1d,NVDA,182.45,False\n"
        "2026-12-04 15:00:00-0500,15m,AMD,212.90,\n",
        encoding="utf-8",
    )
    append_signals_log(log_csv, evals=[], cfg=CONFIG)
    deduped = list(csv.DictReader(log_csv.open(encoding="utf-8")))
    assert len(deduped) == 2
    assert deduped[0]["symbol"] == "NVDA" and deduped[0]["confirmed"] == "True"
    assert deduped[1]["symbol"] == "AMD" and deduped[1]["confirmed"] == "True"

    # 3. summary.json metadata: rules, evaluated_count, skipped_symbols, generated_at_utc, breakout status
    class _StubProvider2:
        def reset_scan_stats(self):
            pass

        def get_scan_stats(self):
            return {"rest_calls": 0, "throttle_events": 0}

        def prepare(self, symbols, refresh_cache=False):
            return list(symbols), []

        def fetch_ohlcv(self, symbol, timeframe, lookback_days=300, refresh_cache=False, asof=None):
            if timeframe == "15m" and symbol == "VOLOPT":
                return df_bk.copy()
            return pd.DataFrame()

    now_closed = df_bk.index[-1].to_pydatetime() + dt.timedelta(minutes=20)
    monkeypatch.setattr(export_site, "now_et", lambda: now_closed)
    sent_alerts: List[str] = []
    monkeypatch.setattr(export_site, "send_telegram_alert", lambda txt: sent_alerts.append(txt) or True)
    summary = export_site.run_export(
        output_dir=tmp_path / "site_data",
        base_dir=tmp_path,
        timeframes=("15m",),
        explicit_symbols=("VOLOPT", "MISSINGCO"),
        provider=_StubProvider2(),
        bars_to_show=60,
    )
    assert summary["evaluated_count"] == 1
    assert summary["skipped_count"] == 1
    assert summary["skipped_symbols"] == ["MISSINGCO"]
    assert summary["generated_at_utc"].endswith("Z")
    assert "rules" in summary and len(summary["rules"]["rules"]) == 9
    assert "Ready" in summary["rules"]["terms"]
    bk_row = summary["results"]["15m"]["breakouts"][0]
    assert bk_row["status"] == "triggered_today"
    assert not sent_alerts  # first export creates baseline summary without spamming

    # Second run with a newly appearing breakout sends Telegram alert cleanly
    class _StubProvider3(_StubProvider2):
        def fetch_ohlcv(self, symbol, timeframe, lookback_days=300, refresh_cache=False, asof=None):
            if timeframe == "15m" and symbol in ("VOLOPT", "NEWBK"):
                return df_bk.copy()
            return pd.DataFrame()

    summary2 = export_site.run_export(
        output_dir=tmp_path / "site_data",
        base_dir=tmp_path,
        timeframes=("15m",),
        explicit_symbols=("VOLOPT", "NEWBK"),
        provider=_StubProvider3(),
        bars_to_show=60,
    )
    assert len(sent_alerts) == 1
    assert "NEWBK" in sent_alerts[0] and "Risk=" in sent_alerts[0]
    assert summary2["evaluated_count"] == 2


def test_phase8_rsi_targets_spy_rs_outcomes_and_daily_wrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import export_site

    df_bk = _make_coiled_breakout_df(n_trend=230, coil_bars=12)
    # Match 1d dates cleanly against a flat SPY benchmark
    idx_1d = pd.bdate_range(end="2026-12-09", periods=len(df_bk), tz=ET)
    df_sym_1d = df_bk.copy()
    df_sym_1d.index = idx_1d
    df_spy_1d = pd.DataFrame(
        {
            "open": [100.0] * len(idx_1d),
            "high": [101.0] * len(idx_1d),
            "low": [99.0] * len(idx_1d),
            "close": [100.0] * len(idx_1d),
            "volume": [1_000_000.0] * len(idx_1d),
        },
        index=idx_1d,
    )

    # Historical winning signal 8 bars ago in site_signals_log.csv
    sig_bar = idx_1d[-9]
    sig_close = float(df_sym_1d.loc[sig_bar, "close"])
    (tmp_path / "site_signals_log.csv").write_text(
        f"timestamp,timeframe,symbol,close,confirmed\n{sig_bar.strftime('%Y-%m-%d 00:00:00-0500')},1d,COILBK,{sig_close:.2f},True\n",
        encoding="utf-8",
    )

    class _StubRsProvider:
        name = "stub"

        def reset_scan_stats(self):
            pass

        def get_scan_stats(self):
            return {"rest_calls": 0, "throttle_events": 0}

        def prepare(self, symbols, refresh_cache=False):
            return list(symbols), []

        def fetch_ohlcv(self, symbol, timeframe, lookback_days=300, refresh_cache=False, asof=None):
            if timeframe == "1d":
                if symbol == "SPY":
                    return df_spy_1d.copy()
                if symbol == "COILBK":
                    return df_sym_1d.copy()
            return pd.DataFrame()

    # Seed prior summary so Telegram new breakout + daily wrap fire cleanly on post-close Wednesday 16:15 ET
    out_dir = tmp_path / "site_data"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(
        json.dumps({"results": {"1d": {"breakouts": [{"symbol": "OTHER", "timestamp": "2026-12-08"}]}}, "daily_summary_date": "2026-12-08"}),
        encoding="utf-8",
    )
    alerts: List[str] = []
    monkeypatch.setattr(export_site, "send_telegram_alert", lambda txt: alerts.append(txt) or True)
    import screener as screener_mod

    frozen = dt.datetime(2026, 12, 9, 16, 15, tzinfo=ET)
    monkeypatch.setattr(export_site, "now_et", lambda: frozen)
    monkeypatch.setattr(screener_mod, "now_et", lambda: frozen)  # keep scan + export clocks in sync
    monkeypatch.setitem(CONFIG["liquidity"], "enabled", False)  # synthetic bars carry tiny dollar volume

    summary = export_site.run_export(
        output_dir=out_dir,
        base_dir=tmp_path,
        timeframes=("1d",),
        explicit_symbols=("COILBK",),
        provider=_StubRsProvider(),
        bars_to_show=60,
    )

    bk = summary["results"]["1d"]["breakouts"][0]
    assert bk["rsi14"] is not None and 0.0 <= bk["rsi14"] <= 100.0
    assert bk["target_2r"] > bk["close"]
    assert bk["target_3r"] > bk["target_2r"]
    assert bk["rs_spy_pct"] is not None
    assert summary["signal_outcomes"]["evaluated_signals"] == 2
    assert summary["signal_outcomes"]["by_timeframe"]["1d"]["count"] == 1
    assert summary["daily_summary_date"] == "2026-12-09"
    assert len(alerts) == 2
    assert "US Tight-Coil Breakout Alert" in alerts[0] and "2R=" in alerts[0]
    assert "Daily Close Wrap" in alerts[1]

    chart_json = json.loads((out_dir / "charts" / "COILBK.json").read_text(encoding="utf-8"))
    assert len(chart_json["timeframes"]["1d"]["rsi14"]) > 0


def test_phase9_high52w_early_entries_and_earnings_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import export_site

    # 1D frame: coiling watchlist (bar right before breakout, dist ~1.75% below 60bH)
    df_1d = _make_coiled_breakout_df(n_trend=230, coil_bars=12).iloc[:-1].copy()
    idx_1d = pd.bdate_range(end="2026-12-09", periods=len(df_1d), tz=ET)
    df_1d.index = idx_1d

    # 15M frame: active breakout
    df_15m = _make_coiled_breakout_df(n_trend=230, coil_bars=12)

    # Seed cache/earnings.json with 1 symbol reporting in 3 days and 1 far away (30d)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "earnings.json").write_text(
        json.dumps(
            {
                "EARLYCO": {"checked": "2026-12-09", "date": "2026-12-12"},
                "FARCO": {"checked": "2026-12-09", "date": "2027-01-10"},
            }
        ),
        encoding="utf-8",
    )

    class _StubEarlyProvider:
        name = "stub"

        def reset_scan_stats(self):
            pass

        def get_scan_stats(self):
            return {"rest_calls": 0, "throttle_events": 0}

        def prepare(self, symbols, refresh_cache=False):
            return list(symbols), []

        def fetch_ohlcv(self, symbol, timeframe, lookback_days=300, refresh_cache=False, asof=None):
            if symbol == "EARLYCO":
                if timeframe == "1d":
                    return df_1d.copy()
                if timeframe == "15m":
                    return df_15m.copy()
            return pd.DataFrame()

    monkeypatch.setattr(export_site, "now_et", lambda: dt.datetime(2026, 12, 9, 16, 15, tzinfo=ET))
    monkeypatch.setitem(CONFIG["liquidity"], "enabled", False)  # synthetic bars carry tiny dollar volume
    summary = export_site.run_export(
        output_dir=tmp_path / "site_data",
        base_dir=tmp_path,
        timeframes=("1d", "15m"),
        explicit_symbols=("EARLYCO",),
        provider=_StubEarlyProvider(),
        bars_to_show=60,
    )

    wl_1d = summary["results"]["1d"]["watchlist"][0]
    assert wl_1d["symbol"] == "EARLYCO"
    assert wl_1d["high_52w"] == pytest.approx(round(float(df_1d["high"].max()), 2))
    assert wl_1d["pct_from_52w_high"] <= 0.0
    assert wl_1d["earnings_days"] == 3
    assert wl_1d["earnings_date"] == "2026-12-12"
    assert wl_1d["early_entry_tfs"] == ["15m"]

    assert len(summary["early_entries"]) == 1
    ee = summary["early_entries"][0]
    assert ee["symbol"] == "EARLYCO" and ee["trigger_tf"] == "15m" and ee["earnings_days"] == 3

    earn_far = export_site._resolve_earnings_map(["FARCO"], cache_dir, _StubEarlyProvider(), dt.date(2026, 12, 9))
    assert earn_far == {}


def test_phase10_7d_forward_testing_trades(tmp_path):
    """7-day forward testing ledger computes SL, 2R target, % gain after BO, and hit outcomes."""
    import export_site

    dates = pd.bdate_range("2026-10-01", periods=30, tz=ET)

    def _make_1d_bars(coil_low: float, trig_close: float, post_closes, post_highs, post_lows):
        rows = []
        for i, d in enumerate(dates):
            if i < 15:
                rows.append((100.0, 102.0, 99.0, 101.0, 100000))
            elif i < 20:
                rows.append((coil_low + 1.0, coil_low + 3.0, coil_low, coil_low + 2.0, 80000))
            elif i == 20:
                rows.append((trig_close - 2.0, trig_close + 0.5, trig_close - 2.5, trig_close, 250000))
            else:
                k = i - 21
                if k < len(post_closes):
                    rows.append((post_closes[k] - 0.5, post_highs[k], post_lows[k], post_closes[k], 150000))
                else:
                    rows.append((trig_close, trig_close + 1.0, trig_close - 0.5, trig_close, 120000))
        return pd.DataFrame(rows, index=dates, columns=["open", "high", "low", "close", "volume"])

    # TARGETWIN: SL=98.0, price=104.0 -> 2R target=116.0. Day 3 hits 117.0!
    df_win = _make_1d_bars(
        98.0,
        104.0,
        [106.0, 109.0, 115.0, 114.0, 116.0, 118.0, 120.0],
        [107.0, 110.0, 117.0, 116.0, 117.0, 119.0, 121.0],
        [103.0, 105.0, 108.0, 112.0, 113.0, 115.0, 117.0],
    )
    # SLHIT: SL=96.0, price=102.0 -> 2R target=114.0. Day 2 hits low 95.0!
    df_sl = _make_1d_bars(
        96.0,
        102.0,
        [101.0, 96.0, 95.0, 97.0, 98.0, 97.5, 96.5],
        [102.5, 101.0, 97.0, 98.5, 99.0, 98.5, 97.5],
        [100.0, 95.0, 94.0, 95.5, 96.5, 96.0, 95.5],
    )
    # OPEN2D: signal near end with only 2 forward sessions, neither target nor SL hit
    dates_short = dates[:23]
    df_open = _make_1d_bars(
        98.0,
        104.0,
        [105.0, 106.5],
        [106.0, 107.5],
        [103.0, 104.0],
    ).iloc[:23]

    sig_ts_win = dates[20].isoformat()
    sig_ts_open = dates_short[20].isoformat()
    csv_path = tmp_path / "signals_log.csv"
    csv_path.write_text(
        "timestamp,timeframe,symbol,close,breakout_level,stop,coil_width_pct,contraction_ratio,vol_ratio,confirmed\n"
        f"{sig_ts_win},1d,TARGETWIN,104.0,103.0,98.0,3.0,0.7,2.0,True\n"
        f"{sig_ts_win},1d,SLHIT,102.0,101.0,96.0,4.0,0.75,1.8,True\n"
        f"{sig_ts_open},1d,OPEN2D,104.0,103.0,98.0,3.0,0.7,1.9,True\n"
        f"{sig_ts_win},1d,FADEDONE,104.0,103.0,98.0,3.0,0.7,1.9,faded\n",
        encoding="utf-8",
    )

    class _StubFwdProvider:
        def fetch_ohlcv(self, sym, tf, lookback_days=300, refresh_cache=False):
            return {"TARGETWIN": df_win, "SLHIT": df_sl, "OPEN2D": df_open}.get(sym, pd.DataFrame())

    out = export_site.compute_signal_outcomes(
        csv_path,
        recent_rows=[],
        provider=_StubFwdProvider(),
        lookback_map={"1d": 260, "1h": 60, "15m": 25},
        max_eval=20,
    )

    by_sym = {t["symbol"]: t for t in out["forward_trades"]}
    assert set(by_sym.keys()) == {"TARGETWIN", "SLHIT", "OPEN2D"}

    w = by_sym["TARGETWIN"]
    assert w["date"] == dates[20].date().isoformat()
    assert w["price"] == 104.0
    assert w["sl"] == 98.0
    assert w["target"] == 116.0
    assert w["days_tracked"] == 7
    assert w["outcome"] == "TARGET HIT"
    assert w["hit_day"] == 3
    assert w["gain_7d_pct"] == pytest.approx((120.0 / 104.0 - 1.0) * 100.0, abs=0.02)
    assert w["peak_7d_pct"] == pytest.approx((121.0 / 104.0 - 1.0) * 100.0, abs=0.02)

    s = by_sym["SLHIT"]
    assert s["sl"] == 96.0
    assert s["target"] == 114.0
    assert s["outcome"] == "SL HIT"
    assert s["hit_day"] == 2
    assert s["days_tracked"] == 7

    o = by_sym["OPEN2D"]
    assert o["days_tracked"] == 2
    assert o["outcome"] == "TRACKING 2/7"
    assert o["gain_7d_pct"] == pytest.approx((106.5 / 104.0 - 1.0) * 100.0, abs=0.02)

    assert out["overall"]["target_hits"] == 1
    assert out["overall"]["sl_hits"] == 1
    assert out["overall"]["win_rate_7d_pct"] == pytest.approx(66.7, abs=0.2)


def test_phase11_weekly_timeframe(tmp_path, monkeypatch):
    """Weekly (1w) bars resample cleanly, respect the Friday 16:00 ET close, avoid Tue-Fri staleness loops, and export."""
    import export_site
    from providers import resample_daily_to_weekly

    # 1. Resampling 5 daily bars of a week into 1 Monday-anchored weekly bar
    days = pd.date_range("2026-12-07 00:00", periods=5, freq="D", tz=ET)
    daily_one_wk = pd.DataFrame(
        {
            "open": [100.0, 102.0, 103.0, 104.0, 106.0],
            "high": [103.0, 105.0, 108.0, 107.0, 111.0],
            "low": [99.0, 101.0, 102.0, 103.0, 105.0],
            "close": [102.0, 103.0, 104.0, 106.0, 110.0],
            "volume": [1000, 1200, 1100, 900, 1500],
        },
        index=days,
    )
    wk_df = resample_daily_to_weekly(daily_one_wk)
    assert len(wk_df) == 1
    assert wk_df.index[0].date() == dt.date(2026, 12, 7)
    assert float(wk_df["open"].iloc[0]) == 100.0
    assert float(wk_df["high"].iloc[0]) == 111.0
    assert float(wk_df["low"].iloc[0]) == 99.0
    assert float(wk_df["close"].iloc[0]) == 110.0
    assert float(wk_df["volume"].iloc[0]) == 5700.0

    # 2. Weekly bar closes Friday 16:00 ET
    w_idx = pd.to_datetime(["2026-11-30", "2026-12-07"]).tz_localize(ET)
    w_two = pd.DataFrame(
        {"open": [100.0, 104.0], "high": [105.0, 112.0], "low": [98.0, 103.0], "close": [104.0, 110.0], "volume": [1000, 1200]},
        index=w_idx,
    )
    assert len(drop_open_bar(w_two, "1w", now=dt.datetime(2026, 12, 10, 14, 0, tzinfo=ET))) == 1
    assert len(drop_open_bar(w_two, "1w", now=dt.datetime(2026, 12, 11, 16, 0, tzinfo=ET))) == 2

    # 3. YFinance _plan_fetch does not consider a Monday-anchored 1w bar stale on Tuesday evening after refresh
    yp = YFinanceProvider(tmp_path / "yf_cache")
    tue_evening = dt.datetime(2026, 12, 8, 16, 30, tzinfo=ET)
    long_w_idx = pd.date_range("2020-01-06", periods=280, freq="W-MON", tz=ET)
    long_w = pd.DataFrame(
        {"open": 100.0, "high": 105.0, "low": 99.0, "close": 102.0, "volume": 50000},
        index=long_w_idx[:-1].append(pd.DatetimeIndex([pd.Timestamp("2026-12-07", tz=ET)])),
    )
    yp.cache.save("WKSYM", "1w", long_w, mtime=tue_evening)
    _, need_bf, need_rec, _ = yp._plan_fetch("WKSYM", "1w", 1800, False, tue_evening, tue_evening)
    assert not need_bf and not need_rec

    # 4. Evaluate weekly coiled breakout + export JSON with "1w"
    wk_dates = pd.date_range("2025-01-06", periods=70, freq="W-MON", tz=ET)
    rows = []
    for i in range(70):
        if i < 63:
            c = 100.0 + i * 1.2
            rows.append((c - 4.0, c + 6.0, c - 6.0, c, 500000))
        elif i < 69:
            rows.append((174.0, 177.0, 171.0, 175.0, 300000))
        else:
            rows.append((175.5, 195.0, 175.0, 194.0, 1400000))
    df_1w = pd.DataFrame(rows, index=wk_dates, columns=["open", "high", "low", "close", "volume"])
    ev_1w = evaluate_latest_bar(df_1w, symbol="WKSYM", timeframe="1w", cfg=CONFIG, now=wk_dates[-1].to_pydatetime() + dt.timedelta(days=5))
    assert ev_1w is not None and ev_1w.passed_required and ev_1w.is_tight_coil

    class _Stub1wProvider:
        def prepare(self, symbols, refresh_cache=False):
            return list(symbols), []
        def reset_scan_stats(self):
            pass
        def get_scan_stats(self):
            return {"rest_calls": 0, "throttle_events": 0}
        def prefetch_scan(self, *args, **kwargs):
            pass
        def fetch_ohlcv(self, sym, tf, lookback_days=300, refresh_cache=False, asof=None):
            if sym == "WKSYM" and tf == "1w":
                return df_1w
            return pd.DataFrame()

    monkeypatch.setattr(export_site, "now_et", lambda: wk_dates[-1].to_pydatetime() + dt.timedelta(days=5))
    monkeypatch.setattr(export_site, "send_telegram_alert", lambda txt: False)
    summary = export_site.run_export(
        output_dir=tmp_path / "site_1w",
        base_dir=tmp_path,
        timeframes=("1w",),
        explicit_symbols=("WKSYM",),
        provider=_Stub1wProvider(),
        bars_to_show=60,
    )
    assert summary["results"]["1w"]["breakout_count"] == 1
    assert summary["results"]["1w"]["breakouts"][0]["symbol"] == "WKSYM"




# ---------------------------------------------------------------------------
# US market structure: NYSE calendar, session alignment, Alpaca provider, liquidity gate
# ---------------------------------------------------------------------------


def test_nyse_calendar_holidays_early_closes_and_session_bars() -> None:
    assert sorted(d.isoformat() for d in nyse_holidays(2026)) == [
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
        "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    ]
    assert sorted(d.isoformat() for d in nyse_early_closes(2026)) == ["2026-11-27", "2026-12-24"]
    # 2025: Carter national day of mourning + Jul 3 early close; 2022: Jan 1 on Saturday is NOT observed Dec 31
    assert dt.date(2025, 1, 9) in nyse_holidays(2025)
    assert dt.date(2025, 7, 3) in nyse_early_closes(2025)
    assert is_trading_day(dt.date(2021, 12, 31))
    assert not is_trading_day(dt.date(2027, 6, 18))  # Juneteenth (Sat) observed Friday

    regular = session_bar_starts(dt.date(2026, 12, 14), "1h")
    assert [t.strftime("%H:%M") for t in regular] == ["09:30", "10:30", "11:30", "12:30", "13:30", "14:30", "15:30"]
    assert len(session_bar_starts(dt.date(2026, 12, 14), "15m")) == 26
    assert len(session_bar_starts(dt.date(2026, 11, 27), "15m")) == 14  # 13:00 early close
    assert session_bar_starts(dt.date(2026, 12, 25), "15m") == []

    # last_session_close skips weekends and holidays and honours early closes (+5 min settle)
    assert last_session_close(dt.datetime(2026, 12, 14, 9, 0, tzinfo=ET)) == dt.datetime(2026, 12, 11, 16, 5, tzinfo=ET)
    assert last_session_close(dt.datetime(2026, 12, 26, 10, 0, tzinfo=ET)) == dt.datetime(2026, 12, 24, 13, 5, tzinfo=ET)

    assert is_market_open(dt.datetime(2026, 12, 14, 10, 0, tzinfo=ET))
    assert not is_market_open(dt.datetime(2026, 12, 14, 9, 15, tzinfo=ET))
    assert not is_market_open(dt.datetime(2026, 12, 25, 11, 0, tzinfo=ET))
    assert not is_market_open(dt.datetime(2026, 12, 24, 13, 30, tzinfo=ET))
    # DST: 10:00 ET is market time whether it's EDT (summer) or EST (winter)
    assert is_market_open(dt.datetime(2026, 7, 15, 14, 0, tzinfo=dt.timezone.utc))
    assert is_market_open(dt.datetime(2026, 1, 15, 15, 0, tzinfo=dt.timezone.utc))


def test_sanitize_drops_extended_hours_and_validates_us_alignment(caplog: pytest.LogCaptureFixture) -> None:
    # Clean 1h sessions plus pre-market (08:00), after-hours (16:30) and a stray Sunday bar, plus an old gap
    bars: List[pd.Timestamp] = []
    days = [dt.date(2026, 11, 30) + dt.timedelta(days=i) for i in range(8) if (dt.date(2026, 11, 30) + dt.timedelta(days=i)).weekday() < 5]
    for d in days:
        for t in session_bar_starts(d, "1h"):
            if d == days[0] and t.hour == 11:
                continue  # older gap (> 5 sessions ago) -> warning only
            bars.append(pd.Timestamp(t))
    bars += [
        pd.Timestamp("2026-12-08 08:00", tz=ET),
        pd.Timestamp("2026-12-08 16:30", tz=ET),
        pd.Timestamp("2026-12-06 10:30", tz=ET),
    ]
    df = pd.DataFrame(
        {"open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 100.0},
        index=pd.DatetimeIndex(sorted(bars)),
    )
    cleaned, dropped = sanitize_candles(df, "1h")
    assert dropped == 3
    caplog.set_level("INFO")
    ok, reason = validate_candles(df, "1h", check_intra_session_gaps=True)
    assert ok, reason
    assert "Dropped 3 extended-hours" in caplog.text

    # NSE-style :15 hourly stamps are rejected as misaligned for the US session
    bad = pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0},
        index=pd.DatetimeIndex([pd.Timestamp("2026-12-08 10:15", tz=ET), pd.Timestamp("2026-12-08 11:15", tz=ET)]),
    )
    ok_bad, reason_bad = validate_candles(bad, "1h")
    assert not ok_bad and "misaligned" in reason_bad

    # 30-minute bars resample into 09:30-anchored hours; the final 15:30 hour holds a single 30m bar
    idx30 = pd.date_range("2026-12-08 09:30", "2026-12-08 15:30", freq="30min", tz=ET)
    df30 = pd.DataFrame({"open": range(13), "high": [x + 1 for x in range(13)], "low": range(13), "close": range(13), "volume": 10.0}, index=idx30)
    hourly = resample_to_session_hours(df30)
    assert [t.strftime("%H:%M") for t in hourly.index] == ["09:30", "10:30", "11:30", "12:30", "13:30", "14:30", "15:30"]
    assert hourly["open"].iloc[0] == 0 and hourly["close"].iloc[0] == 1 and hourly["volume"].iloc[0] == 20.0
    assert hourly["volume"].iloc[-1] == 10.0


class _FakeResp:
    def __init__(self, status: int, payload: Any = None, text: str = "", headers: Optional[Dict[str, str]] = None) -> None:
        self.status_code = status
        self._payload = payload
        self.text = text
        self.headers = headers or {}

    def json(self) -> Any:
        return self._payload


def _alpaca_bar(ts_et: str, o: float, h: float, l: float, c: float, v: float) -> Dict[str, Any]:
    t = pd.Timestamp(ts_et, tz=ET).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v, "n": 10, "vw": c}


def test_alpaca_provider_pagination_extended_hours_resample_retry_and_feed_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import providers as prov_mod

    monkeypatch.setenv("ALPACA_API_KEY_ID", "PKFAKEKEY123")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "fakesecret456")
    now = dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET)  # after the close
    monkeypatch.setattr(prov_mod, "now_et", lambda: now)

    page1 = {
        "bars": {
            "AAPL": [
                _alpaca_bar("2026-12-08 08:00", 99, 100, 98, 99.5, 500),  # pre-market -> dropped
                _alpaca_bar("2026-12-08 09:30", 100, 101, 99, 100.5, 1000),
                _alpaca_bar("2026-12-08 10:00", 100.5, 102, 100, 101.5, 1500),
            ],
            "BRK.B": [_alpaca_bar("2026-12-08 09:30", 500, 501, 499, 500.5, 200)],
        },
        "next_page_token": "tok2",
    }
    page2 = {
        "bars": {
            "AAPL": [
                _alpaca_bar("2026-12-08 15:30", 103, 104, 102, 103.5, 3000),
                _alpaca_bar("2026-12-08 16:30", 103.5, 104, 103, 103.8, 400),  # after-hours -> dropped
            ],
            "BRK.B": [_alpaca_bar("2026-12-08 10:00", 500.5, 502, 500, 501.5, 300)],
        },
        "next_page_token": None,
    }
    calls: List[Dict[str, Any]] = []
    script = [
        _FakeResp(403, text='{"message":"subscription does not permit querying recent SIP data"}'),
        _FakeResp(429, text="too many requests", headers={"Retry-After": "0"}),
        _FakeResp(200, page1),
        _FakeResp(200, page2),
    ]

    class FakeSession:
        def get(self, url: str, params: Dict[str, Any], headers: Dict[str, str], timeout: int) -> _FakeResp:
            assert headers["APCA-API-KEY-ID"] == "PKFAKEKEY123"
            calls.append(dict(params))
            return script.pop(0)

    sleeps: List[float] = []
    prov = AlpacaProvider(
        cache_dir=tmp_path,
        rate_limiter=RateLimiter(min_interval_sec=0.0, max_per_second=1000, max_per_minute=100000),
        retry_base_delay=0.0,
        cache_format="csv",
        session=FakeSession(),
        sleeper=sleeps.append,
    )
    valid, unmapped = prov.prepare(["aapl", "BRK-B"])
    assert valid == ["AAPL", "BRK.B"] and unmapped == []
    prov.prefetch_scan(valid, ["1h"], {"1h": 30})

    # 403 SIP -> IEX fallback, 429 backoff, then 2 pages
    assert [c["feed"] for c in calls] == ["sip", "iex", "iex", "iex"]
    assert calls[0]["symbols"] == "AAPL,BRK.B" and calls[0]["timeframe"] == "30Min"
    assert calls[-1]["page_token"] == "tok2"
    assert prov.feed == "iex" and len(sleeps) == 1

    aapl = prov.fetch_ohlcv("AAPL", "1h", lookback_days=30)
    assert [t.strftime("%H:%M") for t in aapl.index] == ["09:30", "15:30"]
    first = aapl.iloc[0]
    assert (first["open"], first["high"], first["low"], first["close"], first["volume"]) == (100, 102, 99, 101.5, 2500)
    brk = prov.fetch_ohlcv("BRK.B", "1h", lookback_days=30)
    assert len(brk) == 1 and brk["volume"].iloc[0] == 500
    assert len(calls) == 4  # served from the warmed cache

    # Missing credentials give a clear error
    monkeypatch.delenv("ALPACA_API_KEY_ID")
    monkeypatch.delenv("ALPACA_API_SECRET_KEY")
    with pytest.raises(RuntimeError, match="ALPACA_API_KEY_ID"):
        AlpacaProvider(cache_dir=tmp_path / "x").prepare(["AAPL"])


def test_alpaca_delayed_sip_trims_bars_that_look_closed_but_are_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import providers as prov_mod

    monkeypatch.setenv("ALPACA_API_KEY_ID", "PKFAKEKEY123")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "fakesecret456")
    # 11:35 ET with a 15-min delayed SIP feed: data horizon ~11:19:30
    now = dt.datetime(2026, 12, 8, 11, 35, tzinfo=ET)
    monkeypatch.setattr(prov_mod, "now_et", lambda: now)
    seen_end: List[str] = []
    payload = {
        "bars": {
            "MSFT": [
                _alpaca_bar("2026-12-07", 480, 485, 478, 484, 2e7),
                _alpaca_bar("2026-12-08", 484, 488, 483, 487, 9e6),  # today's forming daily bar (kept as forming)
            ]
        },
        "next_page_token": None,
    }
    payload_15 = {
        "bars": {
            "MSFT": [
                _alpaca_bar("2026-12-08 10:45", 484, 485, 483, 484.5, 1e5),  # ends 11:00 <= horizon -> keep
                _alpaca_bar("2026-12-08 11:00", 484.5, 486, 484, 485.5, 9e4),  # ends 11:15 <= horizon -> keep
                _alpaca_bar("2026-12-08 11:15", 485.5, 486, 485, 485.8, 2e4),  # ends 11:30: partial but "closed" -> trim
            ]
        },
        "next_page_token": None,
    }

    class FakeSession:
        def get(self, url, params, headers, timeout):
            seen_end.append(params["end"])
            return _FakeResp(200, payload if params["timeframe"] == "1Day" else payload_15)

    prov = AlpacaProvider(
        cache_dir=tmp_path,
        rate_limiter=RateLimiter(min_interval_sec=0.0, max_per_second=1000, max_per_minute=100000),
        cache_format="csv",
        session=FakeSession(),
        realtime=False,
        feed="sip",
    )
    assert prov.is_delayed
    d1 = prov.fetch_ohlcv("MSFT", "1d", lookback_days=10)
    assert pd.Timestamp("2026-12-08", tz=ET) in d1.index  # forming daily bar retained (screener labels it forming)
    assert seen_end[0] == "2026-12-08T16:19:30Z"  # 11:19:30 ET request horizon (UTC-5)
    m15 = prov.fetch_ohlcv("MSFT", "15m", lookback_days=5)
    assert [t.strftime("%H:%M") for t in m15.index] == ["10:45", "11:00"]


def test_liquidity_gate_skips_illiquid_symbols_in_scan() -> None:
    df_15m = _make_coiled_breakout_df(n_trend=350, coil_bars=12)
    end_d = df_15m.index[-1].date()
    idx_1d = pd.bdate_range(end=pd.Timestamp(end_d, tz=ET), periods=260)
    closes = np.linspace(50.0, 120.0, 260)

    def _daily(price_mult: float, vol: float) -> pd.DataFrame:
        c = closes * price_mult
        return pd.DataFrame({"open": c - 0.2, "high": c + 0.5, "low": c - 0.5, "close": c, "volume": np.full(260, vol)}, index=idx_1d)

    frames = {"LIQ": _daily(1.0, 2_000_000.0), "THIN": _daily(1.0, 5_000.0), "PENNY": _daily(0.03, 50_000_000.0)}
    ok, detail = check_liquidity(frames["LIQ"], CONFIG)
    assert ok and "avg$vol" in detail
    assert check_liquidity(frames["THIN"], CONFIG)[0] is False
    assert check_liquidity(frames["PENNY"], CONFIG)[0] is False

    class LiqProvider(MarketDataProvider):
        name = "liq"
        calls: List[Tuple[str, str]] = []

        def prepare(self, symbols, refresh_cache=False):
            return symbols, []

        def fetch_ohlcv(self, symbol, timeframe, lookback_days, refresh_cache=False, asof=None):
            LiqProvider.calls.append((symbol, timeframe))
            return frames[symbol].copy() if timeframe == "1d" else df_15m.copy()

    stats: Dict[str, Any] = {}
    now = df_15m.index[-1].to_pydatetime() + dt.timedelta(minutes=20)
    results, _, _, _, _ = run_scan_once(
        LiqProvider(), ["LIQ", "THIN", "PENNY"], ["15m", "1d"], cfg=CONFIG, asof=now, stats_out=stats
    )
    assert set(stats["illiquid"]) == {"THIN", "PENNY"}
    assert {e.symbol for e in results["15m"]} == {"LIQ"}
    assert ("THIN", "15m") not in LiqProvider.calls  # intraday fetch skipped for illiquid names


def test_export_scan_window_and_universe_tags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import export_site

    assert export_site.within_scan_window(dt.datetime(2026, 12, 8, 9, 45, tzinfo=ET))
    assert export_site.within_scan_window(dt.datetime(2026, 12, 8, 16, 20, tzinfo=ET))
    assert export_site.within_scan_window(dt.datetime(2026, 12, 8, 16, 30, tzinfo=ET))
    assert not export_site.within_scan_window(dt.datetime(2026, 12, 8, 9, 35, tzinfo=ET))
    assert not export_site.within_scan_window(dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET))
    assert not export_site.within_scan_window(dt.datetime(2026, 12, 25, 11, 0, tzinfo=ET))
    assert not export_site.within_scan_window(dt.datetime(2026, 12, 24, 14, 0, tzinfo=ET))  # early close
    # DST-agnostic UTC cron: 13:45 UTC is 09:45 EDT (in window) but 08:45 EST (outside)
    assert export_site.within_scan_window(dt.datetime(2026, 7, 15, 13, 45, tzinfo=dt.timezone.utc))
    assert not export_site.within_scan_window(dt.datetime(2026, 1, 15, 13, 45, tzinfo=dt.timezone.utc))

    monkeypatch.setattr(export_site, "fetch_sp500_symbols", lambda output_path=None, timeout=25: ["AAPL", "MSFT", "JPM"])
    monkeypatch.setattr(export_site, "fetch_nasdaq100_symbols", lambda output_path=None, timeout=25: ["AAPL", "MSFT", "ASML"])
    syms, tags, counts = export_site.resolve_export_universe(tmp_path)
    assert syms == ["AAPL", "MSFT", "JPM", "ASML"]
    assert tags == {"AAPL": "SP500+NDX", "MSFT": "SP500+NDX", "JPM": "SP500", "ASML": "NDX"}
    assert counts["SP500"] == 3 and counts["NDX"] == 3 and counts["TotalUnique"] == 4
    custom, ctags, _ = export_site.resolve_export_universe(tmp_path, explicit_symbols=["brk-b", "nvda"])
    assert custom == ["BRK.B", "NVDA"] and set(ctags.values()) == {"Custom"}


def test_nyse_universe_parser_tags_and_price_prefilter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import export_site
    from providers import parse_nyse_directory

    directory = "\n".join(
        [
            "ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol",
            "JPM|JPMorgan Chase & Co. Common Stock|N|JPM|N|100|N|JPM",
            "BRK.B|Berkshire Hathaway Inc. Class B|N|BRK.B|N|100|N|BRK.B",
            "AB|AllianceBernstein Holding L.P.  Units|N|AB|N|100|N|AB",
            "ABR$D|Arbor Realty Trust 6.375% Series D Cumulative Redeemable Preferred Stock|N|ABR$D|N|100|N|ABR$D",
            "AAC.U|Ares Acquisition Corporation III Units, each consisting of one Class A share|N|AAC.U|N|100|N|AAC.U",
            "AAC.W|Ares Acquisition Corporation III Redeemable warrants|N|AAC.W|N|100|N|AAC.W",
            "ABXL|Abacus Global Management, Inc. 9.875% Fixed Rate Senior Notes due 2028|N|ABXL|N|100|N|ABXL",
            "JPC|Nuveen Preferred & Income Opportunities Fund|N|JPC|N|100|N|JPC",
            "SPY|SPDR S&P 500 ETF Trust|P|SPY|Y|100|N|SPY",
            "ET|Energy Transfer LP Common Units|F|ET|N|100|N|ET",
            "ZZT|NYSE Test Stock|N|ZZT|N|100|Y|ZZT",
            "File Creation Time: 1213202621:31||||||",
        ]
    )
    assert parse_nyse_directory(directory) == ["JPM", "BRK.B", "AB"]

    monkeypatch.setattr(export_site, "fetch_sp500_symbols", lambda output_path=None, timeout=25: ["AAPL", "JPM"])
    monkeypatch.setattr(export_site, "fetch_nasdaq100_symbols", lambda output_path=None, timeout=25: ["AAPL"])
    monkeypatch.setattr(export_site, "fetch_nyse_symbols", lambda output_path=None, timeout=25: ["JPM", "CHEAP", "THIN", "GOOD"])
    syms, tags, counts = export_site.resolve_export_universe(tmp_path, include_nyse=True)
    assert syms == ["AAPL", "JPM", "CHEAP", "THIN", "GOOD"]
    assert tags["JPM"] == "SP500" and tags["GOOD"] == "NYSE" and tags["CHEAP"] == "NYSE"
    assert counts["NYSE"] == 4 and counts["NYSEOther"] == 3

    idx = pd.date_range("2026-11-02", periods=30, freq="B", tz=ET)

    def _daily(px: float, vol: float) -> pd.DataFrame:
        return pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": vol}, index=idx)

    frames = {"CHEAP": _daily(8.0, 5_000_000), "THIN": _daily(50.0, 10_000), "GOOD": _daily(50.0, 1_000_000)}

    class _Stub:
        prefetched: List[str] = []

        def prefetch_scan(self, symbols, timeframes, lookback, refresh_cache=False):
            self.prefetched = list(symbols)
            assert timeframes == ["1d"]

        def fetch_ohlcv(self, sym, tf, lookback_days, refresh_cache=False):
            return frames.get(sym, pd.DataFrame())

    cfg = copy.deepcopy(export_site.CONFIG)
    cfg["liquidity"]["min_price"] = 10.0
    stub = _Stub()
    kept, new_counts = export_site.prefilter_extended_universe(stub, syms, tags, counts, cfg)
    assert stub.prefetched == ["CHEAP", "THIN", "GOOD"]  # index names are left to the scan's own gate
    assert kept == ["AAPL", "JPM", "GOOD"]
    assert new_counts["ExtendedLiquid"] == 1 and new_counts["ExtendedDropped"] == 2 and new_counts["TotalUnique"] == 3


# ---- Triggered-trade ledger ----

def _ledger_bars(days):
    """days: {"2026-12-08": [(o, h, l, c), ...]} -> 1h bars at 09:30, 10:30 ... (ET)."""
    import pandas as pd

    idx, rows = [], []
    for day, bars in days.items():
        for i, (o, h, l, c) in enumerate(bars):
            idx.append(pd.Timestamp(f"{day} {9 + i}:30", tz="America/New_York"))
            rows.append({"open": o, "high": h, "low": l, "close": c, "volume": 1000})
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx))


def _ledger_row(sym="ABC", tf="1h", ts="2026-12-07 14:30:00-05:00", close=101.0, brk=100.0, stop=98.0):
    return {"symbol": sym, "timeframe": tf, "timestamp": ts, "close": close, "breakout_level": brk, "stop": stop,
            "risk_pct": 2.0, "readiness_score": 4, "sector": "Tech", "universe": "SP500"}


def _flat_day(px=101.0):
    return [(px, px + 0.2, px - 0.2, px)] * 7


def test_trade_ledger_one_trade_per_stock_and_no_duplicates():
    import datetime as dt
    import trade_ledger as tl

    now = dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET)
    ledger = {"trades": []}
    rows = [_ledger_row(tf="1d", ts="2026-12-07 00:00:00-05:00"), _ledger_row(tf="1h")]
    created = tl.register_triggers(ledger, rows, now)
    assert len(created) == 1 and len(ledger["trades"]) == 1
    t = ledger["trades"][0]
    # The 1h bar (closes 15:30) triggers before the daily bar (closes 16:00), so it owns the trade.
    assert t["trigger_tf"] == "1h" and sorted(t["timeframes"]) == ["1d", "1h"]
    assert t["breakout_level"] == 100.0 and t["stop"] == 98.0 and t["status"] == "PENDING"
    assert tl.register_triggers(ledger, rows, now) == []
    assert len(ledger["trades"][0]["trigger_keys"]) == 2


def test_trade_ledger_next_bar_entry_and_target():
    import datetime as dt
    import trade_ledger as tl

    now = dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET)
    ledger = {"trades": []}
    tl.register_triggers(ledger, [_ledger_row()], now)
    t = ledger["trades"][0]
    bars = _ledger_bars({
        "2026-12-07": _flat_day(99.5)[:5] + [(101.0, 101.5, 100.5, 101.2), (101.5, 101.8, 101.0, 101.6)],
        "2026-12-08": [(102.0, 104.0, 101.8, 103.5), (103.5, 108.0, 103.0, 107.0)] + _flat_day(107.0)[:5],
    })
    tl.update_trade(t, bars, now)
    # Trigger bar 14:30 closes 15:30 -> entry is the 15:30 bar's open, 101.5; risk 3.5, target 108.5.
    assert t["entry_price"] == 101.5 and t["target"] == 108.5
    assert t["status"] == "OPEN" and t["sessions_held"] == 2
    bars2 = _ledger_bars({
        "2026-12-07": _flat_day(99.5)[:5] + [(101.0, 101.5, 100.5, 101.2), (101.5, 101.8, 101.0, 101.6)],
        "2026-12-08": [(102.0, 104.0, 101.8, 103.5), (103.5, 109.0, 103.0, 108.8)] + _flat_day(108.8)[:5],
    })
    tl.update_trade(t, bars2, now)
    assert t["status"] == "TARGET" and t["exit_price"] == 108.5 and t["r_multiple"] == 2.0
    frozen = dict(t)
    tl.update_trade(t, _ledger_bars({"2026-12-07": _flat_day(50.0)}), now)
    assert t == frozen


def test_trade_ledger_stop_failed_skipped_and_pending():
    import datetime as dt
    import trade_ledger as tl

    now = dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET)
    day7 = _flat_day(99.5)[:5] + [(101.0, 101.5, 100.5, 101.2)]

    # Stop and target touched in the same bar -> conservative: stopped.
    ledger = {"trades": []}
    tl.register_triggers(ledger, [_ledger_row()], now)
    t = ledger["trades"][0]
    tl.update_trade(t, _ledger_bars({"2026-12-07": day7 + [(101.0, 110.0, 97.0, 100.5)]}), now)
    assert t["status"] == "STOPPED" and t["exit_price"] == 98.0 and t["r_multiple"] == -1.0

    # Session closes back below the breakout level -> failed at that close.
    ledger = {"trades": []}
    tl.register_triggers(ledger, [_ledger_row()], now)
    t = ledger["trades"][0]
    tl.update_trade(t, _ledger_bars({"2026-12-07": day7 + [(101.0, 101.4, 99.0, 99.6)]}), now)
    assert t["status"] == "FAILED" and t["exit_price"] == 99.6 and t["exit_reason"].startswith("Closed back below")

    # Intraday dip below breakout (not yet a session close) -> still open, flagged.
    ledger = {"trades": []}
    tl.register_triggers(ledger, [_ledger_row(ts="2026-12-08 10:30:00-05:00")], now)
    t = ledger["trades"][0]
    tl.update_trade(t, _ledger_bars({"2026-12-08": [(100.5, 101, 100, 100.8)] * 2 + [(101.0, 101.2, 99.4, 99.6)]}),
                    dt.datetime(2026, 12, 8, 12, 40, tzinfo=ET))
    assert t["status"] == "OPEN" and t["below_breakout"] is True

    # Opens at/below the stop -> skipped; no bars after the trigger yet -> pending.
    ledger = {"trades": []}
    tl.register_triggers(ledger, [_ledger_row(), _ledger_row(sym="XYZ", ts="2026-12-07 15:30:00-05:00")], now)
    t, p = ledger["trades"]
    tl.update_trade(t, _ledger_bars({"2026-12-07": day7 + [(97.5, 98.5, 97.0, 98.0)]}), now)
    assert t["status"] == "SKIPPED" and t["r_multiple"] is None
    tl.update_trade(p, _ledger_bars({"2026-12-07": day7 + [(101.0, 101.5, 100.5, 101.2)]}), now)
    assert p["status"] == "PENDING"

    stats = tl.compute_stats(ledger["trades"])
    assert stats["skipped"] == 1 and stats["pending"] == 1 and stats["closed"] == 0


def test_trade_ledger_new_trade_only_after_previous_exit():
    import datetime as dt
    import trade_ledger as tl

    now = dt.datetime(2026, 12, 9, 17, 0, tzinfo=ET)
    ledger = {"trades": []}
    tl.register_triggers(ledger, [_ledger_row()], now)
    t = ledger["trades"][0]
    day7 = _flat_day(99.5)[:5] + [(101.0, 101.5, 100.5, 101.2), (101.0, 101.4, 99.0, 99.6)]
    tl.update_trade(t, _ledger_bars({"2026-12-07": day7}), now)
    assert t["status"] == "FAILED"
    # A trigger whose bar closed before that exit is ignored; a later one opens a new trade.
    assert tl.register_triggers(ledger, [_ledger_row(tf="1d", ts="2026-12-07 00:00:00-05:00")], now) == []
    assert len(tl.register_triggers(ledger, [_ledger_row(ts="2026-12-09 10:30:00-05:00")], now)) == 1
    view = tl.ledger_view(ledger)
    assert view["items"][0]["status"] == "PENDING" and view["stats"]["by_status"]["FAILED"] == 1


def test_trade_ledger_breakdowns_group_by_setup():
    import trade_ledger as tl

    def t(status, r, **kw):
        base = {"status": status, "r_multiple": r, "mfe_r": max(r or 0, 0.5), "trigger_tf": "1h", "readiness_score": 3,
                "rvol_ratio": None, "vol_ratio": 1.7, "coil_tag": "TIGHT", "sector": "Tech", "universe": "NYSE"}
        base.update(kw)
        return base

    trades = [
        t("TARGET", 2.0),
        t("FAILED", -0.5, trigger_tf="1d", readiness_score=1, vol_ratio=0.8, coil_tag="WIDE", sector="Energy"),
        t("STOPPED", -1.0, rvol_ratio=2.4),
        t("OPEN", 0.3, universe="SP500"),
        t("SKIPPED", None, sector="Utilities"),
    ]
    bd = tl.compute_stats(trades)["breakdowns"]
    tf = {g["group"]: g for g in bd["timeframe"]["groups"]}
    assert [g["group"] for g in bd["timeframe"]["groups"]] == ["1H", "1D"]
    assert tf["1H"]["closed"] == 2 and tf["1H"]["win_rate_pct"] == 50.0 and tf["1H"]["avg_r"] == 0.5 and tf["1H"]["open"] == 1
    rv = {g["group"]: g["total"] for g in bd["rvol"]["groups"]}
    # rvol_ratio wins over vol_ratio when present
    assert rv == {"< 1.0x": 1, "1.5-2.0x": 2, "2.0x+": 1}
    assert [g["group"] for g in bd["readiness"]["groups"]] == ["1/4", "3/4"]
    assert "Utilities" not in {g["group"] for g in bd["sector"]["groups"]}  # skipped trades excluded
    assert {g["group"] for g in bd["universe"]["groups"]} == {"Other NYSE ($10+)", "S&P 500"}


def test_trade_ledger_running_total_in_exit_order():
    import trade_ledger as tl

    def t(sym, status, r, exit_time, tf="1h"):
        return {"symbol": sym, "status": status, "r_multiple": r, "exit_time": exit_time, "trigger_tf": tf,
                "trigger_close_et": exit_time}

    trades = [
        t("BBB", "TARGET", 2.0, "2026-12-10T11:30:00-05:00"),
        t("AAA", "FAILED", -0.5, "2026-12-09T16:00:00-05:00", tf="1d"),
        t("CCC", "STOPPED", -1.0, "2026-12-11T10:30:00-05:00"),
        t("DDD", "OPEN", 0.4, None),
        t("EEE", "SKIPPED", None, "2026-12-09T10:30:00-05:00"),
    ]
    curve = tl.running_total(trades)
    assert [p["symbol"] for p in curve] == ["AAA", "BBB", "CCC"]
    assert [p["total_r"] for p in curve] == [-0.5, 1.5, 0.5]
    assert curve[0]["tf"] == "1d" and curve[1]["status"] == "TARGET"
    assert tl.ledger_view({"trades": trades})["curve"] == curve


def test_trade_ledger_fills_missing_sectors_once(tmp_path):
    import datetime as dt
    import trade_ledger as tl

    class NoBars:
        def fetch_ohlcv(self, *a, **k):
            return None

    path = tmp_path / "trades_ledger.json"
    now = dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET)
    row = dict(_ledger_row(), sector="Other")
    calls = []

    def resolver(syms):
        calls.append(list(syms))
        return {"ABC": "Industrials"}

    view = tl.update_ledger(path, [row], NoBars(), {}, now, sector_resolver=resolver)
    assert view["items"][0]["sector"] == "Industrials"
    tl.update_ledger(path, [], NoBars(), {}, now, sector_resolver=resolver)
    assert calls == [["ABC"]]


def test_resolve_sectors_prefers_bundled_map_over_cached_failures(tmp_path):
    import json
    import export_site

    bundled = json.loads(export_site.BUNDLED_SECTORS_FILE.read_text(encoding="utf-8"))
    sym = next(k for k, v in bundled.items() if v != "Other")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "sectors.json").write_text(json.dumps({sym: "Other", "ZZZTEST": "Energy"}), encoding="utf-8")
    out = export_site._resolve_sectors([sym, "ZZZTEST"], cache_dir, provider=object())
    assert out[sym] == bundled[sym]
    assert out["ZZZTEST"] == "Energy"


def test_nasdaq_earnings_calendar_parses_and_caches(tmp_path):
    import datetime as dt
    import export_site as es

    calls = []

    def fake(url):
        calls.append(url)
        if url.endswith("2026-12-15"):
            return {"data": {"rows": [{"symbol": "MU", "time": "time-after-hours"},
                                      {"symbol": "BRK/B", "time": "time-pre-market"}]}}
        if url.endswith("2026-12-17"):
            return {"data": {"rows": [{"symbol": "MU", "time": "time-pre-market"},
                                      {"symbol": "ACN", "time": "time-not-supplied"}]}}
        return {"data": None}

    today = dt.date(2026, 12, 14)  # Monday
    cal = es._fetch_nasdaq_earnings_calendar(today, tmp_path, days_ahead=9, fetch_json=fake)
    assert cal["MU"] == {"date": "2026-12-15", "time": "AMC"}  # earliest date wins
    assert cal["BRK.B"]["time"] == "BMO" and cal["ACN"]["time"] is None
    assert len(calls) == 8  # weekdays only
    # Second call the same day reads the cache
    assert es._fetch_nasdaq_earnings_calendar(today, tmp_path, days_ahead=9, fetch_json=lambda u: 1 / 0) == cal
    within = es._earnings_within(cal, ["MU", "ACN", "AAPL"], today, warn_days=2)
    assert within == {"MU": {"date": "2026-12-15", "days": 1, "time": "AMC"}}


def test_yahoo_earnings_calendar():
    import datetime as dt
    import export_site as es

    def ts(*a):
        return dt.datetime(*a, tzinfo=ET).timestamp()

    quotes = {
        "KBH": {"earningsTimestampStart": ts(2026, 12, 22, 16, 0), "isEarningsDateEstimate": False},
        "CAG": {"earningsTimestampStart": ts(2027, 1, 6, 8, 30), "isEarningsDateEstimate": False},
        "BRK-B": {"earningsTimestampStart": ts(2026, 12, 28, 8, 30), "isEarningsDateEstimate": True},
        "OLD": {"earningsTimestampStart": ts(2025, 5, 9, 8, 30)},  # stale date: unknown, not "no earnings"
        "NONE": {},
    }
    today = dt.date(2026, 12, 22)
    cal = es._fetch_yahoo_earnings_calendar(["KBH", "CAG", "BRK.B", "OLD", "NONE"], today, batch=2,
                                            fetch_quotes=lambda t: [dict(quotes[x], symbol=x) for x in t])
    assert cal == {"KBH": {"date": "2026-12-22", "time": "AMC"}, "CAG": {"date": "2027-01-06", "time": "BMO"},
                   "BRK.B": {"date": "2026-12-28", "time": None, "est": True}}
    within = es._earnings_within(cal, cal, today)
    assert set(within) == {"KBH", "BRK.B"} and within["KBH"]["days"] == 0 and within["BRK.B"]["est"]
    assert es._fetch_yahoo_earnings_calendar(["KBH"], today, fetch_quotes=lambda t: 1 / 0) is None


def test_stored_earnings_dates_expire(tmp_path):
    import datetime as dt
    import json
    import export_site as es

    path = tmp_path / "earnings.json"
    path.write_text(json.dumps({"updated": "2026-12-22", "calendar": {
        "KBH": {"date": "2026-12-22", "time": "AMC"}, "CAG": {"date": "2027-01-06", "time": "BMO"}}}))
    assert set(es._load_stored_earnings(dt.date(2026, 12, 22), path)) == {"KBH", "CAG"}
    assert set(es._load_stored_earnings(dt.date(2026, 12, 23), path)) == {"CAG"}  # already reported: unknown again
    assert es._load_stored_earnings(dt.date(2027, 1, 6), path) is None  # too old to trust
    assert es._load_stored_earnings(dt.date(2026, 12, 22), tmp_path / "missing.json") is None


def test_nasdaq_earnings_calendar_returns_none_when_unreachable():
    import datetime as dt
    import export_site as es

    def boom(url):
        raise RuntimeError("blocked")

    assert es._fetch_nasdaq_earnings_calendar(dt.date(2026, 12, 14), None, fetch_json=boom) is None


def test_market_state_rules():
    import export_site as es

    up = {"above_sma50": True, "above_sma200": True}
    assert es.market_state(up, 62.0) == "HEALTHY"
    assert es.market_state(up, 45.0) == "CAUTION"
    assert es.market_state({"above_sma50": False, "above_sma200": True}, 55.0) == "CAUTION"
    assert es.market_state({"above_sma50": False, "above_sma200": True}, 35.0) == "WEAK"
    assert es.market_state({"above_sma50": True, "above_sma200": False}, 70.0) == "WEAK"
    assert es.market_state(None, 50.0) is None


def test_trade_ledger_breakdowns_by_market_and_earnings():
    import trade_ledger as tl

    def t(status, r, **kw):
        base = {"status": status, "r_multiple": r, "mfe_r": 0.5, "trigger_tf": "1d"}
        base.update(kw)
        return base

    trades = [
        t("TARGET", 2.0, market_state="HEALTHY", earnings_days=None, earnings_checked=True),
        t("FAILED", -0.5, market_state="WEAK", earnings_days=3, earnings_checked=True),
        t("STOPPED", -1.0),
    ]
    bd = tl.compute_stats(trades)["breakdowns"]
    assert [g["group"] for g in bd["market"]["groups"]] == ["Healthy", "Weak", "n/a"]
    assert [g["group"] for g in bd["earnings"]["groups"]] == ["Within 7 days", "None within 7 days", "n/a"]


def _weekly_closes(last_monday, closes):
    """Weekly bars (Monday-dated, like Yahoo) ending with the week of ``last_monday``."""
    import pandas as pd

    idx = pd.date_range(end=pd.Timestamp(last_monday, tz="America/New_York"), periods=len(closes), freq="7D")
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1000}, index=idx)


def test_trade_ledger_weekly_trades_exit_on_weekly_close_below_21ema():
    import datetime as dt
    import trade_ledger as tl

    # Weekly trigger for the week of 2026-11-30 (closes Fri 2026-12-04); entry Monday 2026-12-07 open.
    row = _ledger_row(tf="1w", ts="2026-11-30 00:00:00-05:00", close=101.0, brk=100.0, stop=90.0)
    weekly = _weekly_closes("2026-11-30", [100.0] * 40)  # prior weeks flat at 100 -> 21 EMA = 100

    def run(days, now):
        ledger = {"trades": []}
        tl.register_triggers(ledger, [row], now)
        t = ledger["trades"][0]
        tl.update_trade(t, _ledger_bars(days), now, weekly=weekly)
        return t

    # Mid-week close below the breakout and big rally: no failed exit, no 2R target for 1W.
    t = run({"2026-12-07": [(101.0, 101.2, 100.5, 101.0)] * 6 + [(99.5, 99.6, 99.0, 99.2)],
             "2026-12-08": [(99.2, 125.0, 99.0, 124.0)] + _flat_day(124.0)[:6]},
            dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET))
    assert t["status"] == "OPEN" and t["target"] is None and t["exit_rule"] == "weekly_ema21"
    assert t["max_sessions"] == tl.WEEKLY_MAX_SESSIONS and t["below_breakout"] is False

    # Friday closes below the weekly 21 EMA (prior EMA 100, week close 98 -> EMA ~99.8): exit at Friday's close.
    days = {f"2026-12-{d:02d}": _flat_day(100.5) for d in (7, 8, 9, 10)}
    days["2026-12-11"] = _flat_day(100.5)[:6] + [(100.0, 100.1, 97.9, 98.0)]
    t = run(days, dt.datetime(2026, 12, 11, 17, 0, tzinfo=ET))
    assert t["status"] == "EMA_EXIT" and t["exit_price"] == 98.0 and t["exit_reason"].startswith("Week closed below")
    assert t["ema21"] < 100.0

    # Same dip on Thursday only (Friday recovers): still open, flagged during Thursday's dip.
    days = {f"2026-12-{d:02d}": _flat_day(100.5) for d in (7, 8, 9)}
    days["2026-12-10"] = _flat_day(98.0)
    t = run(days, dt.datetime(2026, 12, 10, 17, 0, tzinfo=ET))
    assert t["status"] == "OPEN" and t["below_ema"] is True

    # The coil-low safety stop still applies intraday.
    t = run({"2026-12-07": [(101.0, 101.2, 89.0, 89.5)]}, dt.datetime(2026, 12, 7, 17, 0, tzinfo=ET))
    assert t["status"] == "STOPPED" and t["exit_price"] == 90.0

    # 1H trades keep the breakout rules.
    ledger = {"trades": []}
    tl.register_triggers(ledger, [_ledger_row()], dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET))
    h1 = ledger["trades"][0]
    tl.update_trade(h1, _ledger_bars({"2026-12-07": _flat_day(99.5)[:5] + [(101.0, 101.5, 100.5, 101.2)] * 2}),
                    dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET))
    assert h1["exit_rule"] == "breakout" and h1["target"] is not None


def _daily_closes(last_day, closes):
    import pandas as pd

    idx = pd.bdate_range(end=pd.Timestamp(last_day, tz="America/New_York"), periods=len(closes))
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1000}, index=idx)


def test_trade_ledger_daily_trades_exit_on_daily_close_below_21ema():
    import datetime as dt
    import trade_ledger as tl

    # Daily trigger on Fri 2026-12-04; entry Mon 2026-12-07 open. Prior daily closes flat at 100 -> 21 EMA = 100.
    row = _ledger_row(tf="1d", ts="2026-12-04 00:00:00-05:00", close=101.0, brk=100.5, stop=95.0)
    daily = _daily_closes("2026-12-04", [100.0] * 60)

    def run(days, now):
        ledger = {"trades": []}
        tl.register_triggers(ledger, [row], now)
        t = ledger["trades"][0]
        tl.update_trade(t, _ledger_bars(days), now, trend_bars=daily)
        return t

    # Close below the breakout (100.5) but above the 21 EMA, then a big rally: no failed exit, no 2R target.
    t = run({"2026-12-07": _flat_day(101.0)[:6] + [(100.4, 100.4, 100.2, 100.3)],
             "2026-12-08": [(100.3, 130.0, 100.2, 129.0)] + _flat_day(129.0)[:6]},
            dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET))
    assert t["status"] == "OPEN" and t["target"] is None and t["exit_rule"] == "daily_ema21"
    assert t["max_sessions"] == tl.TREND_MAX_SESSIONS and t["below_breakout"] is False

    # A day closes below the daily 21 EMA -> exit at that close.
    t = run({"2026-12-07": _flat_day(101.0), "2026-12-08": _flat_day(101.0)[:6] + [(99.5, 99.6, 98.9, 99.0)]},
            dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET))
    assert t["status"] == "EMA_EXIT" and t["exit_price"] == 99.0 and t["exit_reason"] == "Day closed below daily 21 EMA"

    # Intraday dip below the 21 EMA before the close -> open, flagged.
    t = run({"2026-12-08": _flat_day(101.0)[:2] + [(100.0, 100.0, 99.0, 99.2)]},
            dt.datetime(2026, 12, 8, 12, 40, tzinfo=ET))
    assert t["status"] == "OPEN" and t["below_ema"] is True

    # Coil-low safety stop still applies intraday.
    t = run({"2026-12-07": [(101.0, 101.2, 94.0, 94.5)]}, dt.datetime(2026, 12, 7, 17, 0, tzinfo=ET))
    assert t["status"] == "STOPPED" and t["exit_price"] == 95.0


# ---- Volume-event pullbacks ----

def _pullback_daily(touch=True, break_low=False, heavy_down=False, lose_mid=False):
    """~100 rising days, a 3x-volume +10% event day, three quiet days, then (optionally) a dip to the 9 EMA.

    ``heavy_down``: the quiet days are down days on more volume than the up day; ``lose_mid``: a quiet day trades
    below the event day's midpoint."""
    import numpy as np
    import pandas as pd

    idx = pd.bdate_range("2026-07-01", periods=100, tz="America/New_York")
    close = list(np.linspace(100, 120, 100))
    rows = [dict(open=c - 0.2, high=c + 0.3, low=c - 0.3, close=c, volume=1000.0) for c in close]
    prev = close[-1]
    ev_close = prev * 1.10
    rows.append(dict(open=prev, high=ev_close, low=prev * 0.998, close=ev_close, volume=3000.0))
    mid = (ev_close + prev * 0.998) / 2
    for k in range(3):
        cl = ev_close - (0.4 * k if heavy_down else 0.0)
        vol = 2500.0 if (heavy_down and k > 0) else 1200.0
        low = mid - 0.5 if (lose_mid and k == 1) else cl - 0.3
        rows.append(dict(open=cl + 0.2, high=cl + 0.5, low=low, close=cl, volume=vol))
    extra = pd.bdate_range(idx[-1].tz_localize(None) + pd.Timedelta(days=1), periods=5 if touch else 4)
    dates = list(idx) + list(extra.tz_localize("America/New_York"))
    df = pd.DataFrame(rows, index=pd.DatetimeIndex(dates[:len(rows)]))
    if touch:
        ema9 = df["close"].ewm(span=9, adjust=False).mean()
        lvl = float(ema9.iloc[-1])
        low = prev * 0.99 if break_low else lvl - 0.05
        df.loc[pd.DatetimeIndex([dates[len(rows)]])[0]] = dict(open=ev_close - 0.5, high=ev_close, low=low,
                                                               close=lvl + 0.5, volume=1100.0)
    return df


def test_pullback_scan_watch_then_trigger():
    import datetime as dt
    import pullback_scan as ps

    def at(df):
        return dt.datetime.combine(df.index[-1].date() + dt.timedelta(days=1), dt.time(8, 0), tzinfo=ET)

    watch_df = _pullback_daily(touch=False)
    w = ps.scan_symbol(watch_df, "ABC", at(watch_df))
    assert w["status"] == "WATCH" and w["event_vol_x"] >= 2.0 and w["event_gain_pct"] >= 8.0 and w["acc_ok"]
    assert w["buy_level"] > w["stop"] and w["stop_kind"] == "atr2" and w["sessions_left"] == ps.EVENT_WINDOW - 3
    assert abs(w["target_1r"] - (w["buy_level"] + (w["buy_level"] - w["stop"]))) <= 0.02
    assert w["event_low"] < w["event_mid"] < watch_df["high"].iloc[100]

    trig_df = _pullback_daily(touch=True)
    t = ps.scan_symbol(trig_df, "ABC", at(trig_df))
    assert t["status"] == "TRIGGERED" and t["trigger_date"] == str(trig_df.index[-1].date())
    assert t["entry"] == t["buy_level"] and abs(t["target_1r"] - (2 * t["entry"] - t["stop"])) <= 0.02
    # The touch day itself may fall through the midpoint and the event low (bought at the EMA, then managed).
    assert ps.scan_symbol(_pullback_daily(touch=True, break_low=True), "ABC", at(trig_df))["status"] == "TRIGGERED"

    # A pullback that loses the event day's midpoint before the touch is cancelled.
    assert ps.scan_symbol(_pullback_daily(touch=False, lose_mid=True), "ABC", at(watch_df)) is None
    # Down days on heavier volume than up days: shown while watching, but the touch does not trigger.
    heavy = _pullback_daily(touch=False, heavy_down=True)
    assert ps.scan_symbol(heavy, "ABC", at(heavy))["acc_ok"] is False
    heavy_t = _pullback_daily(touch=True, heavy_down=True)
    assert ps.scan_symbol(heavy_t, "ABC", at(heavy_t)) is None

    # A +5% event is too small now; no event at all is nothing.
    small = watch_df.copy()
    small.iloc[100, small.columns.get_loc("close")] = small["close"].iloc[99] * 1.05
    small.iloc[100, small.columns.get_loc("high")] = small["close"].iloc[99] * 1.05
    assert ps.scan_symbol(small, "ABC", at(small)) is None
    no_event = watch_df.copy()
    no_event["volume"] = 1000.0
    assert ps.scan_symbol(no_event, "ABC", at(no_event)) is None


def test_pullback_ledger_buys_at_the_9ema_touch(tmp_path):
    import datetime as dt
    import pullback_scan as ps

    setup = {"symbol": "ABC", "status": "TRIGGERED", "trigger_date": "2026-12-08", "sessions_since_trigger": 0,
             "entry": 123.0, "buy_level": 123.0, "stop": 115.0, "risk_pct": 6.5, "event_date": "2026-12-03",
             "event_gain_pct": 10.0, "event_vol_x": 3.0, "event_low": 112.0, "event_mid": 118.0, "uptrend": True,
             "stop_kind": "atr2", "down_up_vol": 0.7}
    bars = _ledger_bars({
        "2026-12-08": [(125.0, 133.5, 124.5, 125.0), (125.0, 125.2, 122.9, 123.5)] + [(123.5, 124.5, 123.2, 124.0)] * 5,
        "2026-12-09": [(124.0, 126.0, 123.8, 125.5)] * 3 + [(125.5, 131.5, 125.0, 131.2)] + [(131.2, 131.4, 130.0, 130.5)] * 3,
        "2026-12-10": [(129.0, 129.0, 114.0, 114.5)],
    })

    class _Prov:
        def fetch_ohlcv(self, sym, tf, lookback_days=0, refresh_cache=False):
            return bars

    view = ps.update_pullback_ledger(tmp_path / "pb.json", [setup], _Prov(), {"1h": 180},
                                     dt.datetime(2026, 12, 10, 17, 0, tzinfo=ET))
    t = view["items"][0]
    # Bought at 123.00 on the 10:30 bar (the 09:30 bar's high of 133.5 came before the touch and is ignored).
    assert t["entry_price"] == 123.0 and t["entry_time"].startswith("2026-12-08T10:30")
    assert t["exit_rule"] == "pullback_half21" and t["max_sessions"] == 60 and t["setup_kind"] == "VOLEV"
    # Half sold at +1R (131) on 9 Dec; the rest stopped at 115 on 10 Dec: 0.5R - 0.5R = 0R.
    assert t["partial_price"] == 131.0 and t["status"] == "STOPPED" and t["r_multiple"] == 0.0
    assert t["target"] is None and t["down_up_vol"] == 0.7 and view["stats"]["closed"] == 1

    # A setup whose session never reaches the level is skipped, not counted.
    setup2 = dict(setup, symbol="XYZ", buy_level=120.0, entry=120.0)
    view2 = ps.update_pullback_ledger(tmp_path / "pb2.json", [setup2], _Prov(), {"1h": 180},
                                      dt.datetime(2026, 12, 9, 17, 0, tzinfo=ET))
    assert view2["items"][0]["status"] == "SKIPPED"


def _base_daily(touch, low=80):
    """A long uptrend to a peak, a base (``low``: ~20% deep by default; v1 needs 25%+), a recovery to a new high just
    above the peak, two dip days, then (optionally) a dip to the 21 EMA."""
    import numpy as np
    import pandas as pd

    closes = list(np.linspace(50, 100, 181)) + list(np.linspace(100, low, 26)[1:]) + list(np.linspace(low, 101, 41)[1:])
    # Daily ranges of about 5% so the stock passes the ADR >= 4% filter.
    rows = [dict(open=x - 0.2, high=x * 1.025, low=x * 0.975, close=x, volume=1000.0) for x in closes]
    last = closes[-1]
    for k in range(2):
        rows.append(dict(open=last - 0.5, high=last - 0.3, low=last - 1.5, close=last - 1.0 - k, volume=1000.0))
    df = pd.DataFrame(rows, index=pd.bdate_range("2026-01-02", periods=len(rows), tz="America/New_York"))
    if touch:
        e21 = float(df["close"].ewm(span=21, adjust=False).mean().iloc[-1])
        df.loc[df.index[-1] + pd.offsets.BDay(1)] = dict(open=last - 2, high=last - 1.8, low=e21 - 0.1,
                                                         close=e21 + 0.3, volume=1000.0)
    return df


def test_base_pullback_scan_watch_then_trigger():
    import datetime as dt
    import pullback_scan as ps

    # A ~20% base is too shallow for v1 (25-60%).
    shallow = _base_daily(touch=False)
    assert ps.scan_base_symbol(shallow, "ABC", dt.datetime.combine(shallow.index[-1].date() + dt.timedelta(days=1),
                                                                   dt.time(8, 0), tzinfo=ET)) is None

    # One dip day: still above the 9 EMA -> WATCH.
    df = _base_daily(touch=False, low=70).iloc[:-1]
    now = dt.datetime.combine(df.index[-1].date() + dt.timedelta(days=1), dt.time(8, 0), tzinfo=ET)
    w = ps.scan_base_symbol(df, "ABC", now)
    assert w["status"] == "WATCH" and w["kind"] == "BASE" and w["last_close"] > w["ema9"]
    assert 25 <= w["base_depth_pct"] <= 60 and w["base_weeks"] >= 6 and w["adr_pct"] >= ps.BASE_MIN_ADR
    assert w["spread_ok"] is True and w["lock_stop"] < w["lock_at"]

    # Two dip days: the close is between the 21 EMA (buy level) and the 9 EMA -> IN_ZONE.
    df = _base_daily(touch=False, low=70)
    now = dt.datetime.combine(df.index[-1].date() + dt.timedelta(days=1), dt.time(8, 0), tzinfo=ET)
    w = ps.scan_base_symbol(df, "ABC", now)
    assert w["status"] in ("WATCH", "IN_ZONE") and w["buy_level"] <= w["last_close"]
    assert (w["status"] == "IN_ZONE") == (w["last_close"] <= w["ema9"])
    assert w["stop"] < w["buy_level"] and w["sessions_left"] == ps.BASE_WINDOW - 2

    # Same chart but a quiet stock (ADR under 4%) -> filtered out.
    quiet = df.copy()
    quiet["high"] = quiet[["open", "close"]].max(axis=1) * 1.005
    quiet["low"] = quiet[["open", "close"]].min(axis=1) * 0.995
    assert ps.scan_base_symbol(quiet, "ABC", now) is None

    df = _base_daily(touch=True, low=70)
    now = dt.datetime.combine(df.index[-1].date() + dt.timedelta(days=1), dt.time(8, 0), tzinfo=ET)
    t = ps.scan_base_symbol(df, "ABC", now)
    assert t["status"] == "TRIGGERED" and t["trigger_date"] == str(df.index[-1].date())
    assert t["entry"] == t["buy_level"] and t["spread_pct"] >= ps.V1_MIN_SPREAD
    # Stop 3 ATR below; the lock moves it to entry + 0.375 ATR once price is 1.5 ATR up.
    atr = t["lock_atr"]
    assert abs((t["entry"] - t["stop"]) - 3 * atr) < 0.02 and abs(t["lock_at"] - (t["entry"] + 1.5 * atr)) < 0.02

    # The same touch after a slow drift (9 EMA under 2.4% above the 21 EMA the day before) is skipped.
    import pandas as pd
    flat = df.copy()
    k = len(flat) - 12
    flat.iloc[k:-1, flat.columns.get_loc("close")] = float(flat["close"].iloc[k - 1])
    flat.iloc[k:-1, flat.columns.get_loc("open")] = float(flat["close"].iloc[k - 1])
    flat.iloc[k:-1, flat.columns.get_loc("high")] = float(flat["close"].iloc[k - 1]) * 1.025
    flat.iloc[k:-1, flat.columns.get_loc("low")] = float(flat["close"].iloc[k - 1]) * 0.975
    e21 = float(flat["close"].iloc[:-1].ewm(span=21, adjust=False).mean().iloc[-1])
    flat.iloc[-1, flat.columns.get_loc("low")] = e21 - 0.1
    flat.iloc[-1, flat.columns.get_loc("high")] = max(float(flat["high"].iloc[-1]), e21 + 0.5)
    r = ps.scan_base_symbol(flat, "ABC", now)
    assert r is None or r["status"] != "TRIGGERED"

    # No base (a straight uptrend) -> no setup.
    import numpy as np
    import pandas as pd
    straight = pd.DataFrame({"open": np.linspace(50, 120, 260), "high": np.linspace(50.4, 120.4, 260),
                             "low": np.linspace(49.6, 119.6, 260), "close": np.linspace(50, 120, 260), "volume": 1000.0},
                            index=pd.bdate_range("2026-01-02", periods=260, tz="America/New_York"))
    assert ps.scan_base_symbol(straight, "ABC", now) is None


def test_base_pullback_trades_use_their_own_ledger(tmp_path):
    import datetime as dt
    import pullback_scan as ps

    setup = {"symbol": "ABC", "status": "TRIGGERED", "trigger_date": "2026-12-08", "sessions_since_trigger": 0,
             "entry": 123.0, "buy_level": 123.0, "stop": 118.0, "risk_pct": 4.07, "base_peak": 120.0,
             "base_depth_pct": 20.0, "base_weeks": 13.0, "peak_date": "2026-09-01", "local_high": 126.0,
             "high_date": "2026-12-03"}
    bars = _ledger_bars({"2026-12-08": [(125.0, 125.2, 122.9, 123.5)] + [(123.5, 124.5, 123.2, 124.0)] * 6})

    class _Prov:
        def fetch_ohlcv(self, sym, tf, lookback_days=0, refresh_cache=False):
            return bars

    view = ps.update_pullback_ledger(tmp_path / "base.json", [setup], _Prov(), {"1h": 180},
                                     dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET), kind="BASE")
    t = view["items"][0]
    assert t["setup_kind"] == "BASE" and t["setup"] == "BASE_PULLBACK" and t["base_depth_pct"] == 20.0
    assert t["status"] == "OPEN" and t["entry_price"] == 123.0 and t["exit_rule"] == "pullback_ema50x2"
    assert t["target"] is None and t["max_sessions"] == 120
    assert "event_date" not in t or t["event_date"] is None


def test_base_pullback_trade_exits_on_a_close_below_the_50_ema():
    import datetime as dt
    import pandas as pd
    import trade_ledger as tl

    trade = {"id": "x", "symbol": "ABC", "setup_kind": "BASE", "trigger_tf": "1d", "stop": 110.0,
             "breakout_level": 123.0, "entry_level": 123.0, "trigger_close_et": "2026-12-08T09:30:00-05:00"}
    # Buy day dips to 123 and closes at 119 (below the 50 EMA of ~120): not judged on the buy day. The next day
    # closes at 121 (above), then 118 (one close below: still open), then 117 (second close below) -> exit there.
    bars = _ledger_bars({"2026-12-08": [(125.0, 125.2, 122.9, 123.5)] + [(123.5, 123.6, 118.8, 119.0)] * 6,
                         "2026-12-09": [(119.0, 121.5, 118.9, 121.0)] * 7,
                         "2026-12-10": [(121.0, 121.2, 117.9, 118.0)] * 7,
                         "2026-12-11": [(118.0, 118.2, 116.9, 117.0)] * 7})
    daily = pd.DataFrame({"close": [120.0] * 80},
                         index=pd.bdate_range(end="2026-12-07", periods=80, tz="America/New_York"))
    one = dict(trade)
    tl.update_trade(one, bars[bars.index < "2026-12-11"], dt.datetime(2026, 12, 10, 17, 0, tzinfo=ET), trend_bars=daily)
    assert one["status"] == "OPEN" and one["closes_below_ema"] == 1
    tl.update_trade(trade, bars, dt.datetime(2026, 12, 11, 17, 0, tzinfo=ET), trend_bars=daily)
    assert trade["exit_rule"] == "pullback_ema50x2" and trade["target"] is None
    assert trade["status"] == "EMA_EXIT" and trade["exit_price"] == 117.0
    assert "Two daily closes" in trade["exit_reason"] and trade["sessions_held"] == 4


def test_base_pullback_trade_locks_the_stop_after_1_5_atr():
    import datetime as dt
    import pandas as pd
    import trade_ledger as tl

    # Entry 123, ATR 2: lock at 126 moves the stop (110) to 123.75 from the next session.
    trade = {"id": "x", "symbol": "ABC", "setup_kind": "BASE", "trigger_tf": "1d", "stop": 110.0, "lock_atr": 2.0,
             "breakout_level": 123.0, "entry_level": 123.0, "trigger_close_et": "2026-12-08T09:30:00-05:00"}
    bars = _ledger_bars({"2026-12-08": [(125.0, 125.2, 122.9, 124.0)] * 7,
                         "2026-12-09": [(124.0, 126.5, 124.0, 125.0)] + [(125.0, 125.2, 123.6, 124.5)] * 6,
                         "2026-12-10": [(124.5, 124.6, 123.0, 123.5)] * 7})
    daily = pd.DataFrame({"close": [115.0] * 80},
                         index=pd.bdate_range(end="2026-12-07", periods=80, tz="America/New_York"))
    tl.update_trade(trade, bars, dt.datetime(2026, 12, 10, 17, 0, tzinfo=ET), trend_bars=daily)
    assert trade["lock_at"] == 126.0 and trade["lock_stop"] == 123.75 and trade["stop_locked"] is True
    # 12-09's later dip to 123.6 did not stop it (the lock starts the next session); 12-10 did.
    assert trade["status"] == "STOPPED" and trade["exit_price"] == 123.75 and trade["exit_reason"] == "Locked stop hit"
    assert trade["r_multiple"] > 0


def _chain_rows(expiries, oi_per_strike):
    rows = []
    for e in expiries:
        rows.append({"expirygroup": e.strftime("%B %d, %Y"), "strike": None})
        for k in (95, 100, 105):
            rows.append({"expirygroup": "", "strike": f"{k}.00", "c_Openinterest": str(oi_per_strike),
                         "p_Openinterest": "--", "c_Volume": "10", "p_Volume": "5"})
    return rows


def test_options_chain_rating():
    import datetime as dt
    import options_check as oc

    today = dt.date(2026, 12, 16)
    weekly = [today + dt.timedelta(days=d) for d in (2, 9, 16, 23, 30)]
    monthly = [dt.date(2026, 12, 18), dt.date(2027, 1, 15)]
    good = oc.parse_chain(_chain_rows(weekly, 300), today)
    assert good["rating"] == "good" and good["weekly"] and good["expirations_28d"] == 4
    assert good["open_interest"] == 1800 and good["volume"] == 90  # two nearest expirations x 3 strikes
    assert oc.parse_chain(_chain_rows(weekly, 10), today)["rating"] == "thin"
    assert oc.parse_chain(_chain_rows(monthly, 5000), today)["rating"] == "monthly"
    assert oc.parse_chain([], today)["rating"] == "none"


def test_options_map_is_cached_per_day(tmp_path):
    import datetime as dt
    import json
    import options_check as oc

    calls = []

    def fake(sym, day):
        calls.append(sym)
        return None if sym == "ERR" else {"rating": "good" if sym == "AAA" else "monthly", "weekly": sym == "AAA"}

    path = tmp_path / "opts.json"
    day = dt.date(2026, 12, 16)
    m = oc.resolve_options_map(["AAA", "bbb", "ERR"], path, day, fetch=fake)
    assert m["AAA"]["rating"] == "good" and m["BBB"]["rating"] == "monthly" and "ERR" not in m
    assert json.loads(path.read_text())["AAA"]["checked"] == "2026-12-16"
    calls.clear()
    oc.resolve_options_map(["AAA", "BBB", "ERR"], path, day, fetch=fake)
    assert calls == ["ERR"]  # only the failed one is retried the same day
    calls.clear()
    oc.resolve_options_map(["AAA", "BBB"], path, day + dt.timedelta(days=1), fetch=fake, max_lookups=1)
    assert len(calls) == 1  # refresh is capped per run


def test_yahoo_options_rating_and_outages(tmp_path):
    import datetime as dt
    import json
    from types import SimpleNamespace
    import pandas as pd
    import options_check as oc

    today = dt.date(2026, 12, 21)

    def ticker(days, quote):
        side = pd.DataFrame({"strike": [50.0, 95.0, 105.0, 200.0], "openInterest": [9999, 200, 100, 9999],
                             "volume": [1.0, 2.0, None, 1.0]})
        return lambda sym: SimpleNamespace(
            options=tuple((today + dt.timedelta(days=d)).isoformat() for d in days), _underlying=quote,
            option_chain=lambda e: SimpleNamespace(calls=side, puts=side))

    q = {"regularMarketPrice": 100.0}
    good = oc.fetch_yahoo("ABC", today, ticker((3, 10, 18, 25), q))
    assert good["rating"] == "good" and good["open_interest"] == 1200  # far strikes are not counted
    assert oc.fetch_yahoo("ABC", today, ticker((25, 60), q))["rating"] == "monthly"
    assert oc.fetch_yahoo("ABC", today, ticker((), q))["rating"] == "none"
    assert oc.fetch_yahoo("ABC", today, ticker((), {})) is None  # an error answer is not "no options"

    # When the source is down the run stops early and keeps the stored ratings.
    path = tmp_path / "opts.json"
    path.write_text('{"S00": {"rating": "good", "checked": "2026-12-17"}}')
    calls = []
    m = oc.resolve_options_map([f"S{i:02d}" for i in range(90)], path, today, fetch=lambda s, d: calls.append(s))
    assert len(calls) == oc.GIVE_UP_AFTER and m == {"S00": {"rating": "good", "checked": "2026-12-17"}}
    # Also when the source starts refusing part-way: what was read is kept.
    calls.clear()
    oc.resolve_options_map([f"T{i:02d}" for i in range(90)], path, today, workers=1,
                           fetch=lambda s, d: calls.append(s) or ({"rating": "monthly"} if len(calls) <= 25 else None))
    assert len(calls) == 60 and len(json.loads(path.read_text())) == 26


def _volev_frame(closes, event_bar, after):
    """Daily bars: quiet bars from ``closes``, a 5x-volume event bar (open, high, low, close), then ``after`` bars."""
    import pandas as pd

    rows = [dict(open=x, high=x * 1.01, low=x * 0.99, close=x, volume=1000.0) for x in closes]
    o, hi, lo, c = event_bar
    rows.append(dict(open=o, high=hi, low=lo, close=c, volume=5000.0))
    rows += [dict(open=o2, high=h2, low=l2, close=c2, volume=1500.0) for o2, h2, l2, c2 in after]
    return pd.DataFrame(rows, index=pd.bdate_range("2026-01-02", periods=len(rows), tz="America/New_York"))


def test_volume_pullback_skips_bounces_below_the_emas():
    import datetime as dt
    import numpy as np
    import pullback_scan as ps

    # A crash to 80, then a +6% high-volume bounce that still closes below the 9 and 21 EMA (like CIEN, Dec 2026).
    closes = list(np.linspace(150, 100, 140)) + list(np.linspace(98, 80, 6))
    df = _volev_frame(closes, (80.5, 88.5, 80.2, 88.0), [(87.0, 88.0, 86.0, 87.5)])
    now = dt.datetime.combine(df.index[-1].date() + dt.timedelta(days=1), dt.time(8, 0), tzinfo=ET)
    assert ps.scan_symbol(df, "ABC", now) is None


def test_nasdaq_universe_parser_and_tags(tmp_path, monkeypatch):
    import export_site
    from providers import parse_nasdaq_directory

    directory = "\n".join([
        "Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares",
        "SAIL|SailPoint, Inc. - Common Stock|Q|N|N|100|N|N",
        "TENB|Tenable Holdings, Inc. - Common Stock|Q|N|N|100|N|N",
        "QQQ|Invesco QQQ Trust, Series 1|G|N|N|100|Y|N",
        "ABCDW|ABCD Acquisition Corp - Warrant|S|N|N|100|N|N",
        "ABCDU|ABCD Acquisition Corp - Units|S|N|N|100|N|N",
        "BADX|Bad Co - Common Stock|S|N|D|100|N|N",
        "ZXZZT|NASDAQ TEST STOCK|G|Y|N|100|N|N",
        "AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N",
        "File Creation Time: 1216202607:00|||||||",
    ])
    assert parse_nasdaq_directory(directory) == ["SAIL", "TENB", "AAPL"]

    monkeypatch.setattr(export_site, "fetch_sp500_symbols", lambda output_path=None, timeout=25: ["AAPL", "JPM"])
    monkeypatch.setattr(export_site, "fetch_nasdaq100_symbols", lambda output_path=None, timeout=25: ["AAPL"])
    monkeypatch.setattr(export_site, "fetch_nyse_symbols", lambda output_path=None, timeout=25: ["JPM", "HPQ"])
    monkeypatch.setattr(export_site, "fetch_nasdaq_symbols", lambda output_path=None, timeout=25: ["AAPL", "SAIL"])
    syms, tags, counts = export_site.resolve_export_universe(tmp_path, include_nyse=True, include_nasdaq=True)
    assert syms == ["AAPL", "JPM", "HPQ", "SAIL"]
    assert tags["SAIL"] == "NASDAQ" and tags["HPQ"] == "NYSE" and tags["AAPL"] == "SP500+NDX"
    assert counts["NASDAQ"] == 2 and counts["NASDAQOther"] == 1


def _cup_daily(extra=()):
    """Uptrend to 100 (rim 102.5 with 2.5% daily ranges), a fall to 75, a steady climb back to 95, then ``extra``."""
    import numpy as np
    import pandas as pd

    closes = list(np.linspace(50, 100, 150)) + list(np.linspace(100, 75, 31)[1:]) + list(np.linspace(76, 95, 40))
    rows = [dict(open=x * 0.995, high=x * 1.025, low=x * 0.975, close=x, volume=1000.0) for x in closes]
    rows += [dict(open=o, high=h, low=l, close=c, volume=1500.0) for o, h, l, c in extra]
    return pd.DataFrame(rows, index=pd.bdate_range("2026-01-02", periods=len(rows), tz="America/New_York"))


def test_cup_scan_near_rim_breakout_then_trigger():
    import datetime as dt
    import pullback_scan as ps

    def run(df):
        return ps.scan_cup_symbol(df, "ABC", dt.datetime.combine(df.index[-1].date() + dt.timedelta(days=1),
                                                                 dt.time(8, 0), tzinfo=ET))

    near = run(_cup_daily())
    assert near["status"] == "NEAR_RIM" and near["kind"] == "CUP" and near["rim"] == 102.5
    assert near["cup_low"] < 75 and 25 <= near["cup_depth_pct"] <= 30 and near["dist_to_rim_pct"] < 0
    assert near["adr_pct"] >= ps.BASE_MIN_ADR and near["breakout_date"] is None

    broke = run(_cup_daily([(96, 103.5, 95.5, 103)]))
    assert broke["status"] == "BROKE_OUT" and broke["breakout_date"] == str(_cup_daily([(1, 1, 1, 1)]).index[-1].date())

    trig = run(_cup_daily([(96, 103.5, 95.5, 103), (103, 106, 102, 105.5), (105, 105.5, 92.0, 93.0)]))
    assert trig["status"] == "TRIGGERED" and trig["entry"] == trig["buy_level"] and trig["stop"] < trig["entry"]

    # A gap far above the rim is not chased; a quiet stock (ADR under 4%) is filtered out.
    assert run(_cup_daily([(110, 112, 109, 111)])) is None
    quiet = _cup_daily()
    quiet["high"], quiet["low"] = quiet["close"] * 1.004, quiet["close"] * 0.996
    assert run(quiet) is None


def test_cup_trades_use_the_50_ema_exit(tmp_path):
    import datetime as dt
    import pullback_scan as ps

    setup = {"symbol": "ABC", "status": "TRIGGERED", "trigger_date": "2026-12-08", "sessions_since_trigger": 0,
             "entry": 123.0, "buy_level": 123.0, "stop": 115.0, "risk_pct": 6.5, "rim": 120.0, "rim_date": "2026-06-01",
             "cup_low": 90.0, "cup_low_date": "2026-08-01", "cup_depth_pct": 25.0, "cup_weeks": 26.0,
             "breakout_date": "2026-12-01", "adr_pct": 5.0}
    bars = _ledger_bars({"2026-12-08": [(125.0, 125.2, 122.9, 123.5)] + [(123.5, 124.5, 123.2, 124.0)] * 6})

    class _Prov:
        def fetch_ohlcv(self, sym, tf, lookback_days=0, refresh_cache=False):
            return bars

    view = ps.update_pullback_ledger(tmp_path / "cup.json", [setup], _Prov(), {"1h": 180},
                                     dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET), kind="CUP")
    t = view["items"][0]
    assert t["setup"] == "CUP_PULLBACK" and t["setup_kind"] == "CUP" and t["rim"] == 120.0
    assert t["status"] == "OPEN" and t["exit_rule"] == "pullback_ema50" and t["target"] is None
    assert t.get("partial_price") is None  # +1R (131) not reached yet


def test_base_pullback_v2_scan_needs_a_close_back_above_the_21_ema():
    import datetime as dt
    import pullback_scan as ps

    def at(df, hour=8, same_day=False):
        d = df.index[-1].date() if same_day else df.index[-1].date() + dt.timedelta(days=1)
        return dt.datetime.combine(d, dt.time(hour, 0), tzinfo=ET)

    # Waiting: 3 sessions since the high, so 3 sessions left to touch (the touch must come within 5).
    df = _base_daily(touch=False)
    w = ps.scan_base_v2_symbol(df, "ABC", at(df))
    assert w["kind"] == "BASE2" and w["status"] in ("WATCH", "IN_ZONE") and w["sessions_left"] == 3
    assert w["udr"] > ps.V2_MIN_UDR and w["target_1r"] > w["buy_level"] > w["stop"]

    # Touch day closing back above the 21 EMA: bought at that close, stop 2 ATR below.
    df = _base_daily(touch=True)
    t = ps.scan_base_v2_symbol(df, "ABC", at(df))
    assert t["status"] == "TRIGGERED" and t["entry"] == round(float(df["close"].iloc[-1]), 2)
    assert t["entry"] > t["buy_level"] and t["days_to_touch"] == 3
    assert t["target_1r"] == round(t["entry"] + (t["entry"] - t["stop"]), 2)
    deep = _base_daily(touch=True, low=70)
    v1, t2 = ps.scan_base_symbol(deep, "ABC", at(deep)), ps.scan_base_v2_symbol(deep, "ABC", at(deep))
    assert v1["entry"] == v1["buy_level"] and (v1["entry"] - v1["stop"]) > (t2["entry"] - t2["stop"])  # 3 vs 2 ATR

    # Same touch while the day is still forming: TOUCHING (not a trade yet).
    mid = ps.scan_base_v2_symbol(df, "ABC", at(df, hour=14, same_day=True))
    assert mid["status"] == "TOUCHING" and mid["holding_above"] is True

    # A touch that closes below the 21 EMA does not trigger; the setup keeps waiting.
    below = df.copy()
    below.iloc[-1, below.columns.get_loc("close")] = float(below["low"].iloc[-1]) + 0.05
    assert ps.scan_base_v2_symbol(below, "ABC", at(below))["status"] in ("WATCH", "IN_ZONE")

    # Sellers in control (heavy volume on down days) -> filtered out.
    heavy = df.copy()
    down = heavy["close"].diff() < 0
    heavy.loc[down, "volume"] = 10000.0
    assert ps.scan_base_v2_symbol(heavy, "ABC", at(heavy)) is None


def test_base_pullback_v2_trade_buys_the_close_and_sells_half_at_1r(tmp_path):
    import datetime as dt
    import pullback_scan as ps

    setup = {"symbol": "ABC", "status": "TRIGGERED", "trigger_date": "2026-12-08", "sessions_since_trigger": 0,
             "entry": 123.0, "buy_level": 122.0, "stop": 115.0, "risk_pct": 6.5, "base_peak": 120.0,
             "base_depth_pct": 20.0, "base_weeks": 13.0, "peak_date": "2026-09-01", "local_high": 126.0,
             "high_date": "2026-12-05", "adr_pct": 5.0, "udr": 1.3, "days_to_touch": 2}
    touch_day = {"2026-12-08": [(125.0, 125.2, 121.5, 122.5)] * 6 + [(122.5, 123.2, 122.4, 123.0)]}

    class _Prov:
        def __init__(self, bars):
            self.bars = bars

        def fetch_ohlcv(self, sym, tf, lookback_days=0, refresh_cache=False):
            return self.bars

    # Right after the close: open at the close price, nothing traded since.
    path = tmp_path / "v2.json"
    view = ps.update_pullback_ledger(path, [setup], _Prov(_ledger_bars(touch_day)), {"1h": 180},
                                     dt.datetime(2026, 12, 8, 17, 0, tzinfo=ET), kind="BASE2")
    t = view["items"][0]
    assert t["setup"] == "BASE_PULLBACK_V2" and t["status"] == "OPEN" and t["entry_price"] == 123.0
    assert t["entry_time"].startswith("2026-12-08T16:00") and t["udr"] == 1.3 and t["r_multiple"] == 0.0

    # Next day: +1R (131) is reached, so half is sold; the day after, the stop takes the rest: 0.5R - 0.5R = 0.
    bars = _ledger_bars(dict(touch_day, **{"2026-12-09": [(123.5, 131.5, 123.0, 130.0)],
                                           "2026-12-10": [(129.0, 129.0, 114.0, 114.5)]}))
    view = ps.update_pullback_ledger(path, [], _Prov(bars), {"1h": 180},
                                     dt.datetime(2026, 12, 10, 17, 0, tzinfo=ET), kind="BASE2")
    t = view["items"][0]
    assert t["status"] == "STOPPED" and t["partial_price"] == 131.0 and t["partial_r"] == 1.0
    assert t["r_multiple"] == 0.0 and t["exit_price"] == 115.0


def test_cup_v2_needs_depth_and_relative_strength():
    import datetime as dt
    import numpy as np
    import pandas as pd
    import pullback_scan as ps

    df = _cup_daily()  # a ~28% deep cup
    now = dt.datetime.combine(df.index[-1].date() + dt.timedelta(days=1), dt.time(8, 0), tzinfo=ET)
    ok = ps.scan_cup_symbol(df, "ABC", now, rs_rank=85.0)
    assert ok["status"] == "NEAR_RIM" and ok["rs_rank"] == 85.0 and ok["cup_depth_pct"] >= 25
    assert ok["target_1r"] > ok["buy_level"] > ok["stop"] and ok["quiet"] is False
    assert ps.scan_cup_symbol(df, "ABC", now, rs_rank=50.0) is None  # weak relative strength

    # Quiet volume in the last 10 sessions before the breakout -> flagged.
    quiet = df.copy()
    quiet.iloc[-10:, quiet.columns.get_loc("volume")] = 500.0
    assert ps.scan_cup_symbol(quiet, "ABC", now, rs_rank=85.0)["quiet"] is True

    # A shallow cup (about 15% deep) no longer qualifies.
    closes = list(np.linspace(50, 100, 150)) + list(np.linspace(100, 87, 31)[1:]) + list(np.linspace(88, 96, 40))
    rows = [dict(open=x * 0.995, high=x * 1.025, low=x * 0.975, close=x, volume=1000.0) for x in closes]
    shallow = pd.DataFrame(rows, index=pd.bdate_range("2026-01-02", periods=len(rows), tz="America/New_York"))
    assert ps.scan_cup_symbol(shallow, "ABC", now, rs_rank=85.0) is None

    # RS score: 40/20/20/20 of the 3/6/9/12-month returns; ranks are percentiles.
    up = pd.Series(np.linspace(50, 100, 300))
    assert ps.rs_score(up) > ps.rs_score(pd.Series(np.linspace(100, 50, 300))) and ps.rs_score(up.iloc[:100]) is None


def test_base_pullback_v2_options_grade_and_call_plan():
    import datetime as dt
    import pullback_scan as ps

    df = _base_daily(touch=True, low=70)
    now = dt.datetime.combine(df.index[-1].date() + dt.timedelta(days=1), dt.time(8, 0), tzinfo=ET)
    t = ps.scan_base_v2_symbol(df, "ABC", now)
    assert t["status"] == "TRIGGERED"
    for k in ("rv_rank", "rv_calm", "range_atr", "ext50_pct", "strong_reclaim", "two_of_three", "options_grade"):
        assert k in t
    # The checks combine as documented.
    assert t["options_grade"] == (t["rv_calm"] and (t["strong_reclaim"] or t["two_of_three"]))
    if t["options_grade"]:
        assert t["call_strike"] < t["entry"] and t["call_sell_by"] < t["call_expiry"]
    w = ps.scan_base_v2_symbol(df.iloc[:-1], "ABC", now)
    assert "rv_calm" in w and "options_grade" not in w  # waiting: only the volatility check is known

    # Call plan: the next monthly expiry 50+ days out, strike near 0.70 delta, sell 21 days before expiry.
    plan = ps.call_plan(100.0, 0.50, dt.date(2026, 12, 17))
    exp = dt.date.fromisoformat(plan["call_expiry"])
    assert exp.weekday() == 4 and 15 <= exp.day <= 21 and plan["call_dte"] >= 50
    assert 0.62 <= plan["call_delta"] <= 0.78 and plan["call_strike"] < 100 and plan["call_premium_est"] > 0
    assert plan["call_sell_by"] == (exp - dt.timedelta(days=21)).isoformat()


def _momentum_daily(tail_range=0.012, tail_step=0.0005, base=100_000.0):
    """A steady stock that jumps 35% in five days, pulls back, then goes quiet above its 21 EMA."""
    closes = list(np.linspace(40, 60, 230)) + [64, 68, 73, 78, 81] + [80, 82, 79, 81, 78, 80, 77, 79, 78, 79]
    rng = [0.05] * len(closes)
    for _ in range(4):
        closes.append(closes[-1] * (1 + tail_step))
        rng.append(tail_range)
    rows = [dict(open=c, high=c * (1 + r / 2), low=c * (1 - r / 2), close=c, volume=base * 10) for c, r in zip(closes, rng)]
    return pd.DataFrame(rows, index=pd.bdate_range("2026-01-02", periods=len(rows), tz=ET))


def test_momentum_watchlist_rules():
    import momentum_watchlist as mw

    df = _momentum_daily()
    now = dt.datetime.combine(df.index[-1].date() + dt.timedelta(days=1), dt.time(8, 0), tzinfo=ET)
    r = mw.scan_symbol(df, "ABC", now)
    assert r["status"] == "TIGHT" and r["atr_falling"] and r["ranges_shrinking"] and r["tight_closes"]
    assert r["move"] == "LEG" and r["move_pct"] >= 20 and r["perf_1m"] >= 30 and r["range_x"] < 1
    # A list to review only: nothing that reads as an order.
    assert not {"buy_level", "entry", "stop", "target_2r"} & set(r)

    # Wide last bars fail the ATR and range checks, so the stock is not listed.
    assert mw.scan_symbol(_momentum_daily(tail_range=0.12), "ABC", now) is None
    # Two of the three checks: the last close drops 3%, more than half an ATR.
    gap = df.copy()
    gap.iloc[-1, gap.columns.get_indexer(["open", "high", "low", "close"])] *= 0.97
    t = mw.scan_symbol(gap, "ABC", now, rs_rank=95.0)
    assert t["status"] == "TIGHTENING" and not t["tight_closes"] and t["atr_falling"] and t["ranges_shrinking"]
    # Illiquid, or no big move: not listed.
    assert mw.scan_symbol(_momentum_daily(base=1000.0), "ABC", now) is None
    flat = df.copy()
    flat[["open", "high", "low", "close"]] = flat[["open", "high", "low", "close"]].to_numpy() / flat[["close"]].to_numpy() * 50
    assert mw.scan_symbol(flat, "ABC", now, rs_rank=99) is None

    # The bar still forming today is ignored.
    live = pd.concat([df, pd.DataFrame([dict(open=79, high=99, low=60, close=61, volume=9e6)],
                                       index=[df.index[-1] + pd.offsets.BDay()])])
    mid = live.index[-1].to_pydatetime().replace(hour=11)
    assert mw.scan_symbol(live, "ABC", mid) == mw.scan_symbol(df, "ABC", mid)


def test_momentum_watchlist_is_exported_without_trades(tmp_path, monkeypatch):
    import json
    import export_site

    df = _momentum_daily()

    class _Stub:
        def reset_scan_stats(self):
            pass

        def get_scan_stats(self):
            return {}

        def prepare(self, symbols, refresh_cache=False):
            return list(symbols), []

        def fetch_ohlcv(self, symbol, timeframe, lookback_days=300, refresh_cache=False, asof=None):
            return df.copy() if timeframe == "1d" and symbol == "MOMO" else pd.DataFrame()

    monkeypatch.setattr(export_site, "now_et", lambda: df.index[-1].to_pydatetime().replace(hour=16, minute=30))
    export_site.run_export(output_dir=tmp_path / "out", base_dir=tmp_path, timeframes=("1d",),
                           explicit_symbols=("MOMO",), provider=_Stub(), bars_to_show=60)
    s = json.loads((tmp_path / "out" / "summary.json").read_text(encoding="utf-8"))
    assert [(r["symbol"], r["status"]) for r in s["momentum_watchlist"]] == [("MOMO", "TIGHT")]
    assert s["momentum_watchlist"][0]["sector"] and (tmp_path / "out" / "charts" / "MOMO.json").exists()
    assert not list(tmp_path.glob("*momentum*"))  # no ledger


def _session(day: str, vols) -> pd.DataFrame:
    idx = pd.date_range(f"{day} 09:30", periods=len(vols), freq="15min", tz="America/New_York")
    return pd.DataFrame({"open": 10.0, "high": 10.5, "low": 9.5, "close": 10.0, "volume": [float(v) for v in vols]}, index=idx)


def test_double_counted_yahoo_volume_is_removed() -> None:
    from providers import remove_double_counted_volume as clean

    day = dt.date(2026, 12, 30)
    true = [200, 90, 80, 60, 50, 40, 50, 45]
    # The repeat lands inside bar 3: running total 370 + the 30 already traded in that bar.
    bad = list(true)
    bad[3] += 370 + 30
    out = clean(_session("2026-12-30", bad), {day: sum(true)})
    assert out["volume"].tolist() == true

    # Two repeats in one session.
    twice = list(true)
    twice[2] += 290
    twice[6] += 520
    assert clean(_session("2026-12-30", twice), {day: sum(true)})["volume"].tolist() == true

    # A finished day: the official total also has the closing auction, so the excess is smaller than the repeat.
    late = list(true)
    late[6] += 520
    assert clean(_session("2026-12-30", late), {day: sum(true) + 300})["volume"].tolist() == true

    # A repeat inside the first bar (hourly bars).
    first = [200 + 90] + true[1:]
    assert clean(_session("2026-12-30", first), {day: sum(true)})["volume"].tolist() == true

    # A genuine burst larger than everything before it stays: the day's total agrees with it.
    burst = [100, 50, 60, 900, 300, 200]
    df = _session("2026-12-30", burst)
    assert clean(df, {day: sum(burst) * 1.1}) is df
    # No daily total, or a mismatch without the pattern: left alone.
    assert clean(df, {}) is df
    flat = _session("2026-12-30", [100] * 8)
    assert clean(flat, {day: 300.0}) is flat


def test_yfinance_provider_cleans_volume_only_with_a_fresh_daily_total(tmp_path: Path) -> None:
    prov = YFinanceProvider(cache_dir=tmp_path, cache_format="csv")
    prov._download_batch = lambda *a, **k: {}  # type: ignore[method-assign]
    now = pd.Timestamp("2026-12-30 13:00", tz="America/New_York").to_pydatetime()
    bars = pd.concat([_session("2026-12-29", [200, 90, 80, 430, 50]), _session("2026-12-30", [200, 90, 80, 430, 50])])
    daily = pd.DataFrame({"open": 10.0, "high": 10.5, "low": 9.5, "close": 10.0, "volume": [480.0, 480.0]},
                         index=pd.to_datetime(["2026-12-29", "2026-12-30"]).tz_localize("America/New_York"))
    prov.cache.save("WOLF", "15m", bars, mtime=now)
    prov._prefetched_in_scan.add(("WOLF", "15m"))

    def today_and_yesterday():
        v = prov.fetch_ohlcv("WOLF", "15m", 5, asof=now)["volume"]
        return v.iloc[8], v.iloc[3]

    assert today_and_yesterday() == (430, 430)  # no daily bars cached yet
    prov.cache.save("WOLF", "1d", daily, mtime=now)
    assert today_and_yesterday() == (60, 60)
    prov.cache.save("WOLF", "1d", daily, mtime=now - dt.timedelta(minutes=20))
    assert today_and_yesterday() == (430, 60)  # today's daily total is out of date
    assert prov.cache.load("WOLF", "15m")["volume"].iloc[8] == 430  # the cache keeps Yahoo's numbers
