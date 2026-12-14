# Changelog

## US port (2026-12)

Ported from the NSE (India) Tight-Coil screener to US equities. The rule engine, scoring, backtester, dashboard and
static site carry over; market structure and data plumbing were rebuilt.

**Market structure (`providers.py`)**
- US/Eastern (DST-aware) timezone replaces IST. New NYSE calendar: rule-based holidays (observed-date rules, Good Friday,
  Juneteenth from 2022, New Year's Saturday exception), special closures, and 13:00 early closes.
- Session-anchored bars: 15m from 09:30 (26/day), 1h at 09:30..15:30 (last bar 30m). `bar_close_dt`, `drop_open_bar`,
  `is_market_open`, `last_session_close` and validation are calendar-aware (early closes, holiday-shortened weeks).
- `sanitize_candles` removes pre/post-market bars; `validate_candles` enforces US alignment.
- CSV cache reader parses mixed DST offsets (-05:00/-04:00) correctly (UTC round-trip).

**Data providers**
- Removed Angel One SmartAPI, the ScripMaster token map and the SmartWebSocket tick aggregator.
- `YFinanceProvider`: plain US tickers, dash class shares (`BRK-B`), `prepost=False`. Cache planning and batching were
  moved into a shared `_IncrementalBatchProvider` base.
- New `AlpacaProvider` (Market Data v2 `/v2/stocks/bars`): multi-symbol pagination, rate limiting for 200 req/min,
  429/5xx backoff with `Retry-After`, automatic SIP→IEX fallback, a 15-minute delayed horizon on the free plan with
  trimming of incomplete "closed-looking" bars, extended-hours filtering, 30m→1h session resampling, and
  split-adjusted bars.
- Universes: S&P 500, Nasdaq-100, S&P 400/600 from Wikipedia (`lxml`), falling back to the cached file, then the bundled
  `universe/*.txt` snapshot. Symbol normalization (`BRK-B`→`BRK.B`, `NASDAQ:` prefixes, `.US` suffix).

**Screener (`screener.py`)**
- New liquidity gate (`CONFIG["liquidity"]`, `--no-liquidity`): min price and 20-day average dollar volume.
- Benchmark is SPY (`benchmark_symbol`); costs default to 5 bps; Alpaca-sized rate limits.
- CLI: `--sp500`, `--nasdaq100`, `--core`, `--midsmall`, `--refresh-universe`, `--provider alpaca`, `--feed`.
  Removed `--refresh-fno`, `--all-nse`, `--young-ipo`, `--ws`.
- The time-of-day RVol close cap follows the actual (possibly early) session close.

**Site, dashboard & CI**
- Universe tags `SP500` / `NDX` / `SP500+NDX` / `MidSmall`; RS column vs SPY with timestamp-aligned windows; US sector
  names; ET clock with a browser-side NYSE holiday/early-close calendar; `generated_at_et`.
- GitHub Actions: a DST-agnostic UTC cron plus `--market-hours-only` guard, Alpaca secrets/variables, optional `SITE_URL`.
- Removed the original author's Telegram channel links and branding.
- Tests rewritten for US market structure (calendar, DST, Alpaca, liquidity, universes).

---

## Inherited history from the NSE version

Each code-review fix is mapped to the modified files/functions and covering unit tests in `test_screener.py` (NSE version).

## Priority 1 — Data Correctness (`providers.py`)

1. **Daily bar refresh & in-progress `ONE_DAY` bar exclusion**
   - Changed: `last_session_close`, `_strip_in_progress_daily_bar`, `CandleDiskCache.save(..., mtime=...)`, `AngelOneProvider.fetch_ohlcv` in `providers.py`.
   - Fix: Refetch daily bars whenever `cache_mtime < last_session_close(end_dt)` (15:35 IST) instead of weekday arithmetic; never persist today's still-open daily candle to disk cache before close.
   - Test: `test_daily_refresh_uses_mtime_vs_last_session_close_and_skips_after_holiday`

2. **First available bar date persistence for newly listed stocks**
   - Changed: `CandleDiskCache.get_history_start`, `CandleDiskCache.set_history_start`, `AngelOneProvider.fetch_ohlcv`, `YFinanceProvider._plan_fetch`, `YFinanceProvider.prefetch_scan`, `YFinanceProvider.fetch_ohlcv` in `providers.py`.
   - Fix: Persist `history_starts.json` alongside candle caches when backfill returns data starting strictly after the requested lookback window so limited-history stocks do not re-backfill on every scan.
   - Test: `test_newly_listed_symbol_backfills_only_once`

3. **Post-close `15:15` intraday bar refresh guard**
   - Changed: `AngelOneProvider._can_skip_intraday_fetch` in `providers.py`.
   - Fix: Skip post-close refetch of `15:15` intraday bars only when `cache_mtime` is strictly after `15:31` IST of that session.
   - Test: `test_final_15m_bar_refetched_if_cached_before_1531`

4. **CamelCase error payloads & exact rate-limit detection**
   - Changed: `_resp_ok`, `_resp_code`, `_resp_message`, `AngelOneProvider._is_token_error`, `AngelOneProvider._is_rate_limit_error`, `AngelOneProvider._call_get_candle_data` in `providers.py`.
   - Fix: Handle both `status`/`errorcode` and `success`/`errorCode` (uppercased); match rate limits by HTTP status (`403`/`429`) or exact code/message (`AB1010`) instead of `"403"`/`"429"` substrings (preventing false positives on order IDs such as `14032`), preserving `AG8001` re-login.
   - Test: `test_error_handling_camelcase_and_no_substring_rate_limit`

5. **Out-of-hours cleanup, special sessions, and recent-window gap checks**
   - Changed: `sanitize_candles`, `validate_candles` in `providers.py`; `run_scan_once` in `screener.py`.
   - Fix: Drop bars outside `09:15–15:29` and stray single-bar weekends (preserving multi-bar/explicit special sessions) and log dropped counts before validation; fail on intra-session gaps only within the recent window (`recent_sessions_for_gap_check=5` and `recent_bars_for_gap_check=min_bars`), logging warnings for older gaps.
   - Test: `test_validate_candles_drops_ooh_allows_special_session_and_old_gaps`

## Priority 2 — WebSocket, Scan Speed, Batching & Holiday Handling

6. **`TickAggregator` & single in-memory WS forming bar merge (`--ws`)**
   - Changed: `TickAggregator`, `_VerifiedSmartWebSocketV2`, `AngelOneProvider._start_websocket`, `AngelOneProvider._strip_in_progress_intraday_bar`, `AngelOneProvider.fetch_ohlcv` in `providers.py`; pinned `smartapi-python==1.5.5` in `requirements.txt`.
   - Fix: Build forming bars with first-tick open, running H/L, last close, and cumulative-day-volume delta (reset-safe); seed completed bars via REST at bar boundaries without persisting WS forming bars to disk cache; removed duplicate `_apply_ws_tick` call.
   - Test: `test_tick_aggregator_ws_memory_merge_and_sdk_attrs` (includes SDK private-attribute guard for `SmartWebSocketV2`).

7. **Per-bar-boundary intraday skipping, 50-token batch OHLC quotes, and scan telemetry**
   - Changed: `AngelOneProvider.latest_completed_bar_boundary`, `AngelOneProvider._can_skip_intraday_fetch`, `AngelOneProvider._call_get_market_data`, `AngelOneProvider.prefetch_scan`, `AngelOneProvider._rebuild_forming_daily_bar`, `AngelOneProvider.get_scan_stats` in `providers.py`; `CONFIG["rest_bar_delay_seconds"]`, `build_provider`, `run_scan_once`, `main` in `screener.py`.
   - Fix: Poll intraday REST once per completed bar boundary (+ configurable `rest_bar_delay_seconds=5`); batch `getMarketData("OHLC", {"NSE": tokens})` in chunks of `<= 50`; print `REST calls`, `Throttle events`, and elapsed scan time, warning if elapsed exceeds `--interval`.
   - Test: `test_bar_boundary_skip_and_batch_ohlc_quotes`

8. **`YFinanceProvider` batch downloading**
   - Changed: `YFinanceProvider.prefetch_scan`, `YFinanceProvider._extract_ticker_slice` in `providers.py`; `run_scan_once` in `screener.py`.
   - Fix: Batch missing/stale tickers (~40 per `yf.download(..., group_by="ticker", auto_adjust=False, threads=True)`) and write per-symbol caches prior to rule evaluation.
   - Test: `test_yfinance_batch_download_chunks_and_warms_cache`

9. **Failure-aware holiday detection**
   - Changed: `classify_missing_today_bars`, `run_scan_once`, `main` in `screener.py`.
   - Fix: Count per-scan fetch successes vs exceptions; log NSE holiday only when fetches succeed without today's bars; otherwise log first error and force re-login.
   - Test: `test_holiday_detection_distinguishes_errors_from_holidays`

## Priority 3 — Signal Lifecycle, RVol & Parameter Sweep (`screener.py`)

10. **Confirmation tracking in `signals_log.csv`, Telegram forming tags, and first-scan logging**
    - Changed: `RuleEval`, `is_bar_closed_at`, `drop_open_bar`, `append_signals_log`, `build_arg_parser` (`--telegram-confirm`), `main` in `screener.py`.
    - Fix: Persist `confirmed` (`False`/`True`/`faded`) in `signals_log.csv`, update forming rows once bar close passes, tag Telegram alerts `(forming)` vs `(confirmed)` with `--telegram-confirm` follow-ups, and consistently log/alert on the first scan.
    - Test: `test_signals_log_confirmation_and_faded_transitions`

11. **Time-adjusted `RVol` on forming bars**
    - Changed: `compute_same_tod_rvol`, `evaluate_bar_at`, `evaluate_latest_bar`, `format_scan_report`, `run_scan_once` in `screener.py`.
    - Fix: Compute time-of-day cumulative 15m `RVol` over prior 20 sessions; use `RVol` on forming bars for `--volume` and `bonuses["volume"]`, while reporting both `VolX` and `RVol`.
    - Test: `test_tod_rvol_used_on_forming_bars_and_reported`

12. **Parameter grid sweep (`--sweep`) preserving `CONFIG` thresholds**
    - Changed: `SWEEP_GRID`, `run_parameter_sweep`, `build_arg_parser` (`--sweep`), `main` in `screener.py`; `README.md`.
    - Fix: Keep existing `CONFIG` rule thresholds unchanged; add `--sweep` evaluating `contraction_ratio` (`0.70..1.05`) vs `1h` (`2.0..3.5%`) and `15m` (`1.0..1.5%`) coil widths using a chronological First-Half / Second-Half out-of-sample split.
    - Test: `test_parameter_sweep_keeps_config_and_splits_halves`

## Priority 4 — Backtest Realism & Diagnostics (`screener.py`)

13. **Backtest entry timing, cost bps, cooldown dedup, CIs, Nifty excess & gap split**
    - Changed: `CONFIG["backtest"]`, `_bootstrap_mean_ci95`, `_summarize_returns`, `_compute_forward_frame`, `_load_nifty_benchmark`, `_prepare_backtest_frames`, `_evaluate_backtest_windows`, `_format_backtest_section`, `run_backtest_suite`, `run_backtest`, `build_arg_parser`, `main` in `screener.py`.
    - Fix: Added `--entry next_open|close` (default `next_open`), `--cost-bps` (default `10`), per-symbol signal dedup cooldowns (`1d`: 5, `1h`: 8, `15m`: 12), 95% bootstrap CIs with `<30` low-sample warning, Nifty 50 (`^NSEI`) excess return with clean skip when unavailable, survivorship-bias warning + `--historical-symbols`, and intraday `ExclGap` vs `InclGap` returns.
    - Test: `test_backtest_next_open_cost_dedup_ci_nifty_and_overnight_gap_split`

## Priority 5 — Dashboard UX & Reliability (`dashboard.py`, `providers.py`)

14. **Resource caching, fragment auto-refresh, config drift, SRI & fallbacks**
    - Changed: `load_or_refresh_scrip_master` in `providers.py`; `_get_cached_provider`, `config_differs`, `resolve_universe`, `evals_to_dataframe`, `near_misses_to_dataframe`, `coiling_watchlist_to_dataframe`, `render_screenshot_controls`, `_render_symbol_chart_panel`, `main` in `dashboard.py`.
    - Fix: Added `@st.cache_resource` provider caching and date-keyed in-memory scrip master caching; replaced blocking `time.sleep` + `st.rerun()` with `@st.fragment(run_every=...)`; stored `runtime_cfg` in `scan_state` and disabled stale `PASS`/`FAIL` badges when sidebar rules change; pinned `html2canvas@1.4.1` SHA-384 SRI integrity hash; added fallback to cached `fno_symbols.txt` / default list with warning on NSE fetch failure; surfaced `Status` (`Forming`/`Confirmed`) and `RVol` columns.
    - Test: `test_dashboard_config_drift_fno_fallback_rvol_columns_and_scrip_cache`

## Security & Dependency Pinning

15. **Log secret redaction & pinned requirements**
    - Changed: `SecretRedactionFilter`, `register_secret`, `install_secret_redaction_filter` in `providers.py`; `setup_logging` in `screener.py`; `requirements.txt`.
    - Fix: Attached redaction filter to root, screener, provider, HTTP, and SmartAPI loggers to mask API keys, JWTs (`Bearer ...`), TOTP secrets/codes, PINs, feed tokens, and Telegram bot tokens; pinned all dependencies in `requirements.txt`.
    - Test: `test_secret_redaction_filter_masks_credentials_and_tokens`
