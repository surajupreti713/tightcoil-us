# Screener dashboard

A local page that shows US stocks in a quiet pullback and how far each one is through today's breakout. It uses public Yahoo data. Educational tool only, not financial advice.

## Run
```
cd setup_dashboard
../.venv/bin/python server.py          # then open http://127.0.0.1:8790
```
- Only this computer can open the page. Ctrl+C stops the server.
- The first run on an empty `data/` folder downloads two years of daily bars. Yahoo blocks a few thousand requests in a row, so this takes several scans; each one continues where the last stopped.
- Leave the server running past 16:20 New York time if you can. It then stores most of the day's bars from about 30 quote requests. They are provisional: on the next days each scan replaces 150 of them with Yahoo's own daily bars. Without the evening scan, the next start has to fetch some 2,000 bars one by one, which can take several minutes.
- Only one program can use `data/` at a time. Stop the server before running `engine.py` or `export_static.py`.
- While the market is open and the page is open, it rescans about every 2.5 minutes (4 quote requests plus a small slice of slow-changing volume data).
- Before the open it shows the last finished day. After the close it shows today. The date menu holds the last 60 sessions.
- For a finished day, RVOL is the full day's volume divided by the 20-day average.

## What the columns mean
| Column | Rule |
|---|---|
| Close % | (price - low) / (high - low) |
| Progress | 1/3 fixed, plus 1/6 each for: above yesterday's high (all or nothing), close 70%, body 100%, range 70% (partial credit) |
| Waiting on | first trigger that is not met |
| % from LoD | (price - low) / 10-day simple average true range, today included |
| RVOL | volume so far / 20-day average volume by the same minute |
| Body, Range | today's size as % of yesterday's; a red candle counts as 0% body |
| Universe | price > $3, ATR(14) > 3%, 20-day average volume > 750K and dollar volume > $1M. The page then shows only NYSE and Nasdaq stocks priced above $10 that have weekly options (`wanted` in `app.js`). Weekly options come from Cboe's public list, renewed daily; past dates use today's list. `weeklys.txt` is the fallback |
| Setup gates | Trend, Momentum, Base, Contraction, using completed days before the shown date |
| Setup name | the four-setup rules of `tradingview/momentum_breakout.pine`; blank if none fits |
| Strength | our own rank, setups only: average rank among the day's setups on closeness to the 1-year closing high, 9 EMA above 21 EMA and 21 EMA above 50 EMA (in ATR), all from completed days. In our test (weekly-option stocks, Jul 2025 to Dec 2026) the top third gained about 1 point more than the rest over 10 days; the edge is small and uncertain |
| Grade | our own formula: 50% volume, 25% trend, 25% progress |

## Known limits
- The setup gates are partly our own choices, tuned on one day.
- Thin names use a shared volume curve that puts 17.1% of a normal day before 10:25. Measured, it is 13.4% for the whole universe and 10.5% for its thin names, so their RVOL is probably about a third too low at that time.
- RVOL uses that curve up to 55% of minutes traded, a name's own 20-day profile from 75%, and a mix between.
- Past dates use today's list of stocks. Names delisted since then are missing, so older universes and setup counts are incomplete.

## Published page
`export_static.py` runs one scan and writes the page and its data to `docs/setups/`. The workflow `update-setups.yml` runs it about every 30 minutes in market hours and once after the close, and keeps `data/` between runs. The published page reads those files, so its Refresh button loads the newest published scan and does not start one.

## Yahoo quirks handled
- One-minute and five-minute bars sometimes carry the whole day's running volume in a single bar. Live volume comes from quotes instead, and the history is checked against each day's true volume.
- About 4% of past opening bars have no volume, so some 20-day profiles are slightly low. Not repaired.
- If Yahoo's previous close is more than 0.5% off the stored close, the history is fetched again. A split or stock dividend that Yahoo has applied or reported is handled exactly. A gap up to 5% that Yahoo does not explain (usually a cash dividend) is shown and named in the note. A larger one shows no values.
- The time shown is that of the typical quote, not of the request. A scan fails, and the last good one stays, if prices are more than 20 minutes old or more than 5% of the stocks have no price from today (looser in the first 10 minutes).
- A day on which nobody traded although the calendar expected a session is recorded as a closure and checked again after the next session.

## Files
| File | Purpose |
|---|---|
| `engine.py` | cache, scan, past dates (`python engine.py` runs one scan) |
| `formulas.py`, `gates.py`, `setups.py` | live columns, universe and gates, setup names |
| `market.py`, `yahoo.py` | trading calendar, data requests |
| `server.py` | local web server |
| `export_static.py` | writes the published page |
| `test_engine.py` | offline tests: `../.venv/bin/python -m pytest test_engine.py` |
| `data/` | cache, not in git; safe to delete |
