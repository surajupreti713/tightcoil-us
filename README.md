# US Tight-Coil Momentum-Breakout Screener

A multi-timeframe (`1h`, `1d`, `1w` by default; `15m` optional via `--tf`) **volatility-contraction ("tight coil") breakout screener for US stocks**
(S&P 500, Nasdaq-100, all NYSE- and Nasdaq-listed common stocks, optionally S&P 400/600, or your own watchlist). It's a port of the NSE (India) Tight-Coil project,
rebuilt around US market structure:

- **NYSE calendar**: holidays (incl. Good Friday, Juneteenth, observed-date rules, special closures like 2025-01-09) and
  13:00 ET early closes (Jul 3, day after Thanksgiving, Christmas Eve).
- **US/Eastern, DST-aware** timestamps everywhere. Bars are anchored to the 09:30 open: 15m = 26 bars/day, 1h bars start
  at 09:30 … 15:30 (the last hourly bar is 30 minutes, like TradingView's session hours).
- **Extended-hours data is filtered out**: only regular-session bars are evaluated.
- **Liquidity gate**: price ≥ $5 and 20-day average dollar volume ≥ $10M by default.
- **SPY benchmark** for relative strength (`RS SPY`) and backtest excess returns.
- **US cost model**: 5 bps round trip by default (raise it for small caps).

> Educational tool only. Nothing here is financial advice. Backtest and paper-trade before risking money.

## The rules (all required unless noted)

| Rule | 15m / 1h | 1d / 1w |
|---|---|---|
| Trend | EMA9 > EMA21 > EMA50 > EMA200 | Close > EMA50 > EMA200 (recent IPOs: EMA50/EMA21) |
| EMAs rising | EMA21 & EMA50 up over 10 bars | over 5 (1d) / 4 (1w) bars |
| Breakout | Close > 40-bar (15m) / 20-bar (1h) high, or a descending-wedge trendline break | 60-bar (1d) / 26-bar (1w) high, or wedge |
| Fresh | No breakout in the prior 5 bars | same |
| Not extended | ≤ 3% (15m) / 6% (1h) above EMA21 | ≤ 13% (1d) / 25% (1w) |
| Strong close | Close in the top 30% of the bar | same |
| Coil width | 3..12-bar box ≤ 1.5% (15m) / 3.5% (1h) | bonus on 1d/1w (6% / 12%) |
| Contraction | Coil range < 1.05x the 30-bar baseline | bonus on 1d/1w |
| Volume (optional `--volume`) | > 1.5x avg, or time-of-day RVol on forming bars | same |

Bonuses (EMA hug, flat top, range expansion), Readiness score, DryVol, stop (coil low), Risk %, and 2R/3R targets are
reported for every setup. All thresholds live in `CONFIG` at the top of `screener.py`.

> **Tuning note:** thresholds were originally tuned on Indian equities. US large caps are generally less volatile, so
> run `python screener.py --sweep --sp500` (first-half / second-half split) and `--backtest` before trusting the
> defaults.

## Setup

```bash
pip install -r requirements.txt
```

## Data providers

| Provider | Cost | Keys | Notes |
|---|---|---|---|
| `yfinance` (default) | Free | None | 15m history ≈ 60 days, 1h ≈ 730 days, daily/weekly unlimited |
| `alpaca` | Free Basic plan works | `ALPACA_API_KEY_ID`, `ALPACA_API_SECRET_KEY` | History back to 2016 on every timeframe, 200 req/min. See below. |

Yahoo sometimes counts part of the day's volume twice in its 15m and 1h bars. When a session's bars add up to more than
that day's official volume, `YFinanceProvider` removes the repeat before any volume is used (the cache keeps Yahoo's numbers).

**Alpaca feeds** (`--feed` or `ALPACA_FEED`):
- `sip` (default): full consolidated market volume. On the **free** plan the most recent 15 minutes can't be queried,
  so scans run ~15 minutes behind, and any bar that "looks closed" but is missing its last minutes is trimmed.
  With a paid SIP subscription set `ALPACA_REALTIME=1`.
- `iex`: real-time on the free plan, but IEX is only a small slice of US volume, so absolute volumes are low.

If your account isn't permitted SIP data, the provider switches to IEX automatically and logs a warning.

```bash
# macOS / Linux
export ALPACA_API_KEY_ID="your_key_id"
export ALPACA_API_SECRET_KEY="your_secret"
# Windows PowerShell
$env:ALPACA_API_KEY_ID="your_key_id"; $env:ALPACA_API_SECRET_KEY="your_secret"
```

Get free keys at <https://app.alpaca.markets> → API Keys (a paper-trading account is enough).
Never commit keys; they're also redacted from logs automatically.

## Usage

```bash
# One scan of the default liquid-50 list, all timeframes, with near misses
python screener.py --once --near

# S&P 500 / Nasdaq-100 / both / mid+small caps (lists refresh daily from Wikipedia, bundled fallback offline)
python screener.py --once --sp500
python screener.py --once --core --tf "1d,1w"
python screener.py --once --midsmall --tf 1d

# Every NYSE-listed common stock priced $10+ (list refreshes daily from Nasdaq Trader's symbol directory)
python screener.py --once --nyse --min-price 10 --tf 1d

# Every Nasdaq-listed common stock priced $10+ (Nasdaq Trader's nasdaqlisted.txt; slow: about 3,000 names)
python screener.py --once --nasdaq --min-price 10 --tf 1d

# Your own watchlist (one per line or comma-separated; BRK.B, BRK-B, NASDAQ:NVDA, AAPL.US all accepted)
python screener.py --once --symbols my_list.txt

# Run continuously during regular hours (every 180 s), using Alpaca
python screener.py --core --provider alpaca --interval 300
```

Useful flags:
- `--closed-only` evaluates only completed bars (forming bars are otherwise labelled `(forming)`)
- `--volume` makes the volume rule required
- `--no-liquidity` disables the price/dollar-volume gate
- `--asof "2026-12-02 13:30"` replays a scan at a past **ET** time
- `--backtest [--backtest-days 120] [--entry close] [--cost-bps 10] [--historical-symbols past.txt]` runs a zero
  look-ahead backtest with 1/3/5/10-bar forward returns, CI95, dedup, overnight-gap split, and vsSPY
- `--sweep` runs a parameter grid with an H1/H2 split
- `--telegram` / `--telegram-confirm` send alerts (set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`)
- `--always` scans outside market hours

## Dashboard

```bash
streamlit run dashboard.py
```

The dashboard has universe pickers (S&P 500, Nasdaq-100, combined, mid/small, custom), a provider selector,
a liquidity toggle, rule-threshold sliders, TradingView-style charts with the coil box, EMAs and pivots, a rule
checklist, the signals log, and a backtest runner. Times are shown in ET.

`python app_launcher.py` opens the same dashboard in a native desktop window (needs `pywebview`). If you package it with
PyInstaller, include the `universe/` folder as data.

## Static website on GitHub Pages

1. Push this folder to a new GitHub repo (branch `main`), including `.github/workflows/update-site.yml`,
   `export_site.py`, `requirements-ci.txt`, `universe/`, and `docs/`.
2. **Settings → Pages**: Deploy from a branch → `main` / `/docs`.
3. **Settings → Actions → General → Workflow permissions**: Read and write.
4. Optional **Settings → Secrets and variables → Actions**:
   - Secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (alerts); `ALPACA_API_KEY_ID`, `ALPACA_API_SECRET_KEY`
   - Variables: `TIGHTCOIL_PROVIDER=alpaca` (default is yfinance); `SITE_URL=https://<you>.github.io/<repo>/`
     (adds the link to Telegram alerts)
5. **Actions → Update US Tight-Coil Screener Site → Run workflow** (tick *force* to run outside market hours).

The site scans the S&P 500, the Nasdaq-100, every NYSE-listed common stock (`--include-nyse`) and every
Nasdaq-listed common stock (`--include-nasdaq`), keeping only stocks with a last close of at least $10
(`--min-price 10`) and the usual $10M average daily dollar volume. NYSE and Nasdaq names outside the two indexes are
pre-filtered on daily bars first, so hourly and weekly data is only downloaded for names that qualify. They appear under
**Other NYSE ($10+)** and **Other Nasdaq ($10+)** on the site. With both, a run takes longer (the workflow allows 90
minutes and queues the next run rather than cancelling a slow one). The dashboard offers both lists too ("All
NYSE-listed (slow)", "All Nasdaq-listed (slow)").

The workflow runs hourly Mon–Fri at :30, 10:30 … 16:30 ET, right after each 1h bar closes (1h bars are 09:30-aligned);
the 16:30 run picks up the final 15:30–16:00 bar and the full daily bar. GitHub cron is UTC, so the schedule covers both EDT and EST, and
`--market-hours-only` skips runs outside 09:40 ET to 55 minutes after the close, as well as NYSE holidays.

Preview locally:
```bash
python export_site.py --output-dir docs/data --include-nyse --min-price 10   # add --include-midsmall or --provider alpaca
python -m http.server 8765 -d docs                    # open http://localhost:8765
```

### Triggered Trades (Track Record)

Every breakout the site reports becomes a tracked trade in `trades_ledger.json` (`trade_ledger.py`), committed by the workflow:

- **One trade per stock.** If a stock already has an open or pending trade, later triggers (for example 1H then 1D) are attached to it instead of opening a second trade.
- **Plan saved at trigger time:** breakout level, stop (coil low), signal close, readiness, volume, coil width, sector and universe.
- **Next-bar entry:** the open of the first 1h bar after the trigger bar closes (next hour for 1H, next session for 1D, next week for 1W). Risk R = entry - stop; target = entry + 2R. A trade that opens at or below the stop is marked Skipped.
- **Lifecycle:** Pending -> Open -> Target hit / Stopped out / Failed breakout (a session closes back below the breakout level) / Expired (20 sessions). Stop wins if stop and target are touched in the same bar. Open trades trading below the breakout level are flagged.
- **1D and 1W trades use a trend exit**: the coil low stays as an intraday safety stop, but there is no 2R target and no failed-breakout exit. A 1D trade ends when a day closes below the daily 21 EMA; a 1W trade ends when a week closes below the weekly 21 EMA (at that Friday's close, or Thursday's before a Friday holiday). Both show as "21 EMA exit"; otherwise trades end after 120 sessions. Open trades trading below their 21 EMA are flagged. Trades opened by a 1H trigger keep the breakout rules even if a 1D or 1W trigger is attached later. In the S&P 500 + Nasdaq-100 backtest (2018-2026) the weekly rule was clearly the best weekly exit; the daily rule was about level with "2R target, no failed exit" overall but weaker from 2024 on.
- The first run back-fills the ledger from recent logged breakouts that still re-qualify on current data.
- **Results by setup:** win rate, average R, total R and best R grouped by timeframe, readiness score, relative volume
  at trigger, coil (tight/wide), sector and universe, shown under *Results by Setup* on the Track Record tab.
- **Market and earnings at trigger:** each new trade also records the market check state and whether earnings were
  due within 7 days, so *Results by Setup* can show whether those matter.
- **Running total of R:** every closed trade in the order it closed, adding up its R, with a dashed end point that
  counts open trades as if they closed now. Filter by timeframe; hover a point for the trade. Shown under
  *Running Total of R* on the Track Record tab.

### Market check, earnings and My Positions

- **Market check** (banner above the view tabs): SPY and QQQ against their 50- and 200-day averages, breadth (share
  of scanned stocks above their 21-day EMA) and how many breakouts are firing. *Healthy* = SPY above both averages
  and breadth at least 50%; *Weak* = SPY below its 200-day, or below its 50-day with breadth under 40%; otherwise
  *Caution*.
- **Earnings warning:** the next earnings date of every scanned stock comes from Yahoo's quote service (150 stocks per
  request). Stocks and open trades reporting within 7 days get an *Earnings Nd* badge (BMO = before the open, AMC =
  after the close); `~` marks a date the company has not confirmed. Yahoo turns away these
  requests from GitHub's servers, so the site uses `universe/earnings_dates.json` there, and Nasdaq's public calendar
  if that file is over two weeks old. **About once a week, run `python scripts/refresh_market_info.py` on your own
  machine** and commit the two files it writes (earnings dates and option ratings).
- **My Positions:** press *I bought* on an open trade, *I bought this* on a chart, or *Add position*, and enter your
  real price, date, shares, stop and target. The site tracks each one against the latest scanned price (Holding,
  Below breakout, At or below stop, Target reached) and moves it to *Sold* when you record the sale. Positions live
  only in that browser's local storage; use *Export* / *Import* (a JSON file) to move them between devices.
  Browser notifications, when turned on, also fire when a position reaches its stop or target.

### Volume pullbacks (Pullbacks tab)

A daily setup, scanned over every stock with daily data (`pullback_scan.scan_symbol`). These are the v2 rules from
the Dec 2026 research (three research tracks: event quality, the pullback, exits):

- **Event day:** volume at least 2x its 50-day average, the stock **up 8% or more** (4-6% events barely made money),
  a close in the upper half of the day's range and above the 9 and 21 EMAs.
- **Pullback:** for the next 20 sessions, wait for the first pullback to the daily 9 EMA (yesterday's value). The
  pullback must **hold the event day's midpoint** (any low below it before the touch cancels the setup), and its
  **down days must trade on lighter volume than its up days** (checked at the touch; *Watching* rows show the
  current ratio). Plain "drying volume" (low pullback volume versus average) did not help in the backtest.
- **Trade:** bought at the 9 EMA when price trades down to it (or at the open if it opens below), stop **2x ATR**
  below the buy, **half sold at +1R** (on the buy bar only a close at or above it counts), the rest exits on a daily
  close below the 21 EMA (only once half is sold), the stop, or after 60 sessions (exit rule `pullback_half21`).
  A trade's R and % count both halves.
- Triggered setups become trades in `pullbacks_ledger.json`. Trades under the earlier rules (4%+ events, event-low
  stop, 2R target) are kept in `archive/pullbacks_ledger_v1.json`.
- **Backtest** (S&P 500 + Nasdaq-100, 2018-2026): 560 trades, 61% winners (60% before 2024, 62% from 2024), +3.2%
  average and median per trade, profit factor 2.0, +1.8% without the 5 best stocks; +0.15% per day held versus
  +0.065% for holding these stocks at random. The earlier rule: 44% winners, +0.7%, +0.067% per day (no edge).
  A 3x ATR stop with half sold at +0.5R reached 74% winners and +2.9%, with a stop about 11% wide.

### Base pullbacks (Pullbacks tab, second section)

`pullback_scan.scan_base_symbol` (v1). These are the Dec 2026 rules from five research tracks (base quality, relative
strength and market context, the pullback itself, exits, and an out-of-sample feature screen):

- **Base:** volatile stocks (ADR 4%+) that fell **25-60%** from a peak 30+ sessions back (shallower bases added
  nothing over any new 20-day high), then make a new 20-day high within 5% below / 10% above that peak while above the
  50 and 200 EMAs.
- **Buy:** the first touch of the prior day's 21 EMA within 15 sessions of the latest high (a new high restarts the
  clock), at min(open, EMA), **only if the 9 EMA was 2.4%+ above the 21 EMA the day before** (a strong push into the
  pullback; a slow drift is skipped). A close below the 50 EMA cancels the setup.
- **Trade:** stop **3 ATR** below the buy level. Once the high reaches entry + 1.5 ATR, the stop moves to entry +
  0.375 ATR from the next session (`trade_ledger.LOCK_AT_ATR` / `LOCK_STOP_ATR`, rule `pullback_ema50x2`). Exit after
  **two daily closes in a row below the 50 EMA**, or 120 sessions. The wider stop means about half the usual position
  size for the same dollar risk.
- Ledger `base_pullbacks_ledger.json`; trades under the earlier rules (12-35% base, 1.5 ATR stop, one close below the
  50 EMA) are in `archive/base_pullbacks_ledger_v1.json`.
- **Backtest** (S&P 500 + Nasdaq-100, 2018-2026, ADR 4%+): 197 trades, 58% winners (59% before 2024, 58% from 2024),
  +11.0% average and +1.6% median per trade, profit factor 3.9, +5.0% without the 5 best stocks; across all stocks
  62% winners and +5.9%. The earlier rule: 31% winners, +4.4% average, -3.6% median. Worst 5% of trades about -16%.
  Did not help: relative-strength rank, market-trend filters, quiet pullbacks, selling half at +1R, adding to winners.

### Base pullback v2 (Pullbacks tab, second section)

The same base setup with the rules that tested best for win rate (research, Dec 2026), shown next to the original
base pullbacks so the two can be compared live. `pullback_scan.scan_base_v2_symbol`:

- **Quick pullback:** the touch of the prior day's 21 EMA must come within 5 sessions of the latest high
  (`V2_MAX_DAYS`). In the backtest, slower pullbacks lost money on average.
- **Buyers in control:** 50-day volume on up days above volume on down days (`V2_MIN_UDR`). ADR 4%+.
- **Entry:** a day that touches the 21 EMA and **closes back at or above it**; bought at that close. During the day
  the setup shows as *Touching* (holding above / below the EMA). A touch that closes below the EMA keeps waiting.
- **Stop** 2x ATR below the entry. **Exit:** half the position at +1R; the rest on a daily close below the 50 EMA,
  the stop, or after 120 sessions. Ledger `base_pullbacks_v2_ledger.json`; a trade's R and % count both halves.
- **Backtest** (S&P 500 + Nasdaq-100, 2018-2026, ADR 4%+): 143 trades, 52% winners (53% before 2024, 50% from 2024),
  +5.1% average and +1.9% median per trade, profit factor 2.5, versus 31% / +4.5% / -3.6% for the original rule.
  Without the 5 best stocks about +1.7% per trade (the same as the original rule).

#### Options-grade badge (Base pullback v2)

From the Dec 2026 call-options research (five agents: web playbook, fast follow-through, option P&L simulator,
short-hold exits, volatility/earnings/regime). A triggered v2 setup is **Options-grade** when the stock is calm (its
20-day realized volatility is below the top third of its 1-year range, `OPT_MAX_RV_RANK`) and either the reclaim day is
strong (range >= 1 ATR and a close >= 7% above the 50 EMA) or 2 of 3 hold: an earnings-like gap (4%+ on 2x volume) in
the last 60 sessions, a 25%+ base, an entry >= 7% above the 50 EMA. Each one shows a suggested call (`call_plan`: the
monthly expiry ~60 days out near 0.70 delta, priced with IV = 1.15 x the average of 20/60-day realized vol; sell by 21
days before expiry) and warns when the next earnings date (or, when no date is known, asks you to check it) falls before that.
Call rules: sell half when the stock reaches +1R, the rest if the call falls 30% from its best close, at the stock stop,
or by the sell-by date. Modelled backtest (no real option quotes): ADR 4%+ 68 trades, 63% winners, +16% average on
premium; ADR 3%+ 145 trades, 59%, +10%; calls on all v2 signals at ADR 3%+ lost money. A stopped trade loses about
40-50% of the premium. Debit spreads, short-dated at-the-money calls and a 10-day time stop did worse.

### Base cup detector (Pullbacks tab, fourth section)

`pullback_scan.scan_cup_symbol` looks for a cup-shaped base whose right side climbs in higher highs and higher lows.
These are the v2 rules from the Dec 2026 research (three tracks: entry, cup shape and context, exits):

- **Cup:** for look-backs of 60 to 500 sessions, the rim is the highest high in the window (ignoring the last 10
  sessions) and the cup low the lowest low after it. Valid when the cup is **25-65% deep** (15-25% cups lost money
  without the best few stocks), the rim is 5+ weeks back and the low 9+ sessions back, the right side split in thirds
  makes a higher low and a higher high in each third, and the close is between 10% below and 5% above the rim and
  above the 50 EMA.
- **Strong stocks only:** ADR 4%+ and an IBD-style relative-strength rank of **70+** (`rs_score`: 40% of the 3-month
  return plus 20% each of the 6/9/12-month returns, ranked across every stock the site scans; `rs_ranks`).
- **Stages:** *Near rim* (waiting up to 20 sessions for a break above the rim; a gap of more than 5% above it is not
  chased), *Broke out* / *In zone* (waiting up to 15 sessions after the latest high for the first pullback to the
  daily 21 EMA), *Triggered* (that touch). A close below the 50 EMA cancels a setup.
- **Trade:** bought at the 21 EMA touch, 1.5x ATR stop, **half sold at +1R**, the rest exits on a daily close below
  the 50 EMA or after 120 sessions. Ledger `cup_pullbacks_ledger.json`; trades under the earlier rules are in
  `archive/cup_pullbacks_ledger_v1.json`.
- **Quiet before breakout** badge: volume in the 10 sessions before the breakout under 0.9x its 50-day average.
- **Backtest** (S&P 500 + Nasdaq-100, 2020-2026, ADR 4%+): 161 trades, 53% winners (57% before 2024, 49% from 2024),
  +7.9% average and +1.7% median per trade, profit factor 3.4, +4.0% without the 5 best stocks. The earlier rule:
  32% winners, +7.4% average, -3.3% median. With the old exit (no half sale) the same filters made 39% winners and
  +14.2%. Quiet-before-breakout cups: about 65% winners on 60 trades. Of the cup trades, almost all the profit came
  from 21 EMA touch days that closed back above the EMA.

### Momentum watchlist (its own tab, no buy signals)

`momentum_watchlist.py` lists strong stocks that made a big move and are now going quiet near their 21 EMA, based on
the process Oliver Wiedmaier publishes in the Voyage Trading Report (the exact cutoffs are ours). It is a list of charts
to review: no entries, stops, alerts, Buy buttons or ledger. It uses closed daily bars only.

- **Liquid and volatile:** $10+, $10M+ average daily dollar volume, ATR(14) of 4%+.
- **Strong:** up 30%+ in 1 month, 50%+ in 3 months or 100%+ in 1 year, or a relative-strength rank of 90+.
- **Big move:** a 10%+ day on 2x volume (last 10 sessions), 20%+ in 5 days (last 40), or three 2%+ up days in a row on
  above-average volume (last 20).
- **Resting:** 21 EMA above the 50 EMA, and the close from 1 ATR below to 1.5 ATR above the 21 EMA.
- **Tightness:** ATR lower than 5 sessions ago; the last 3 daily ranges smaller than the 10 before; the last 2 closes
  within half an ATR. *Tight* passes all three, *Tightening* two.
- **Why no buy signals:** buying the range-expansion breakout from *Tight* setups (1,648 stocks, 2017-2026) won 26% of
  2,229 trades, +1.1% average and -3.6% median, profit factor 1.29, no better than similar stocks that were not tight.
  Almost all the profit came from 2020 and 2025.

### Weekly options filter

`options_check.py` rates the option chain of every stock that appears on a list, from Yahoo's option data with
Nasdaq's public data as backup (cached in `options_quality.json`, refreshed once a day):

- **good:** weekly expirations (3+ expirations in the next 28 days) and at least 1,000 contracts open across the
  near-the-money strikes of the two nearest expirations;
- **thin:** weeklies, but less open interest; **monthly:** no weeklies; **none:** no listed options.

The site's **Weekly options** switch (on by default; `?opts=0` turns it off) hides every stock that is not rated
*good*, including stocks not rated yet, from the scanner lists, the pullback setups and the momentum watchlist. If a
run cannot reach either source it keeps the stored ratings (see `scripts/refresh_market_info.py` above). Each rated stock shows a small badge with its rating. Trade records are not filtered, so their statistics stay complete. Bid/ask spreads are
not used, because outside market hours they are stale.

The site logs its breakouts to `site_signals_log.csv`. The local dashboard and `screener.py` write `signals_log.csv`,
which is git-ignored, so local scans never mix into the site's results.

Sectors come from the bundled `universe/sectors.json`, because Yahoo rejects company-info lookups from GitHub's
servers. Refresh it occasionally on your own machine with `python scripts/build_sectors.py` and commit the result.

## Tests

```bash
python -m pytest -v
```

The suite covers the NYSE calendar and DST, session alignment, extended-hours filtering, the Alpaca provider
(pagination, 429 backoff, SIP→IEX fallback, delayed-feed trimming, 30m→1h resampling), yfinance batching, the
liquidity gate, universe parsing and fallbacks, the rule engine, backtests, and the site exporter.

## Universe files

`universe/sp500.txt`, `universe/nasdaq100.txt`, `universe/nyse.txt` and `universe/nasdaq.txt` are bundled snapshots
(Dec 2026), used only when the live refresh (Wikipedia for the indexes, Nasdaq Trader's `otherlisted.txt` for NYSE and
`nasdaqlisted.txt` for Nasdaq) fails. The Nasdaq list drops ETFs, test issues, deficient/delinquent issuers, warrants,
units, rights and preferreds. The NYSE list keeps
common stocks and share classes such as `BRK.B`, and drops ETFs, preferreds, warrants, units, rights, notes and
closed-end funds. Index membership changes regularly. For honest backtests use `--historical-symbols` with past
constituents.
