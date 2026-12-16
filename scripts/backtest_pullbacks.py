"""Backtest two pullback setups on daily bars (S&P 500 + Nasdaq-100):

1. BASE  : a cup-like base (12-35% deep, 30+ sessions from the prior peak), price recovers to a new 20-day high
           within 5% below / 10% above the prior peak while in an uptrend, then pulls back to the 9 or 21 EMA.
2. VOLEV : a volume event day (volume >= 2x its 50-day average, up >= 4%, close in the upper half of the range),
           then the first pullback to the 9 or 21 EMA within 20 sessions, before the event-day low breaks.

Control: PLAIN = any new 20-day high in an uptrend (no base), then the same pullback, to see what the base adds.
Plus random next-open entries in uptrending stocks with the same stop distances and exits.

Triggers: "touch" buys at the prior day's EMA value when price trades down to it;
          "confirm" waits for a close above the 9 EMA and above the prior day's high, then buys the next open.
Run:  .venv/bin/python scripts/backtest_pullbacks.py
"""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
logging.disable(logging.CRITICAL)

from providers import YFinanceProvider, normalize_us_symbol, read_symbol_lines  # noqa: E402
from screener import CONFIG, compute_indicators  # noqa: E402

COST = 5 / 10000
SPLIT = pd.Timestamp("2024-01-01", tz="America/New_York")
WINDOW = 15          # sessions after the latest local high (BASE/PLAIN) in which a pullback may come
EVENT_WINDOW = 20    # sessions after a volume event
CONFIRM_DAYS = 5     # sessions after the touch to get a confirmation close
EXITS = {
    "hold 10 days (no stop)": ("time", None, 10),
    "stop + 1R target, 20d": ("target", 1.0, 20),
    "stop + 2R target, 20d": ("target", 2.0, 20),
    "stop + exit on close < 21 EMA, 120d": ("ema21", None, 120),
    "stop + exit on close < 50 EMA, 120d": ("ema50", None, 120),
}


def simulate(a, ei, entry, stop, exit_def, intraday_entry=False):
    o, h, l, c, e21, e50 = a["open"], a["high"], a["low"], a["close"], a["ema21"], a["ema50"]
    n = len(o)
    kind, tr, mx = exit_def
    if ei >= n or not (entry > stop > 0):
        return None
    risk = entry - stop
    if kind == "time":
        j = ei + mx - 1
        return None if j >= n else (c[j], j)
    tgt = entry + tr * risk if kind == "target" else np.inf
    for j in range(ei, min(n, ei + mx)):
        if l[j] <= stop:
            return (o[j] if (j > ei and o[j] < stop) else stop), j
        # On a day bought intraday (touch), the high may have come before the dip: only a close at/above counts.
        if (h[j] >= tgt) if not (intraday_entry and j == ei) else (c[j] >= tgt):
            return (o[j] if (j > ei and o[j] > tgt) else tgt), j
        if j > ei and kind == "ema21" and c[j] < e21[j]:
            return c[j], j
        if j > ei and kind == "ema50" and c[j] < e50[j]:
            return c[j], j
    if ei + mx > n:
        return None
    return c[ei + mx - 1], ei + mx - 1


def pullback_trigger(a, start, last_high, k, trigger, setup, ev_low=None):
    """Scan forward from ``start`` for a pullback to EMA k. Returns (entry_idx, entry_px, stop) or None."""
    o, h, l, c = a["open"], a["high"], a["low"], a["close"]
    ema, e9, e50, atr = a[f"ema{k}"], a["ema9"], a["ema50"], a["atr14"]
    n = len(o)
    hi = h[last_high]
    limit = EVENT_WINDOW if setup == "VOLEV" else WINDOW
    for u in range(start, n):
        if (u - start >= limit) if setup == "VOLEV" else (u - last_high > limit):
            return None
        if setup != "VOLEV" and h[u] > hi:  # new local high: the pullback clock restarts
            hi, last_high = h[u], u
            continue
        lvl = ema[u - 1]
        if l[u] > lvl:
            # No touch today; cancel if the setup broke (event low lost / close below the 50 EMA).
            if (l[u] < ev_low) if setup == "VOLEV" else (c[u] < e50[u]):
                return None
            continue
        if setup == "VOLEV" and lvl <= ev_low * 0.995:
            return None  # the EMA sits below the event low: price broke the event low on the way down
        if trigger == "touch":
            entry = min(o[u], lvl)
            stop = ev_low * 0.995 if setup == "VOLEV" else entry - 1.5 * atr[u - 1]
            return u, entry, stop
        for v in range(u, min(n - 1, u + CONFIRM_DAYS + 1)):
            if setup == "VOLEV" and l[v] < ev_low:
                return None
            if setup != "VOLEV" and c[v] < e50[v]:
                return None
            if c[v] > e9[v] and c[v] > h[v - 1]:
                stop = float(np.min(l[last_high if setup != "VOLEV" else start:v + 1])) * 0.995
                return v + 1, o[v + 1], stop
        return None
    return None


def arm_days(a, setup):
    h, l, c, v = a["high"], a["low"], a["close"], a["volume"]
    up = (c > a["ema50"]) & (a["ema50"] > a["ema200"])
    n = len(c)
    out = []
    if setup == "VOLEV":
        avgv = pd.Series(v).shift(1).rolling(50).mean().to_numpy()
        prev = np.r_[np.nan, c[:-1]]
        rng = np.where(h > l, (c - l) / np.where(h > l, h - l, 1), 0)
        ok = (v >= 2 * avgv) & (c / prev - 1 >= 0.04) & (rng >= 0.5)
        for e in np.flatnonzero(ok):
            if 210 < e < n - 2:
                out.append((e, bool(up[e])))
        return out
    hh20 = pd.Series(h).rolling(20).max().to_numpy()
    for t in np.flatnonzero((h >= hh20) & up):
        if t < 210 or t > n - 3:
            continue
        if setup == "PLAIN":
            out.append((t, True))
            continue
        w0, w1 = t - 150, t - 25
        ip = w0 + int(np.argmax(h[w0:w1]))
        peak = h[ip]
        low = float(np.min(l[ip:t]))
        depth = (peak - low) / peak
        if 0.12 <= depth <= 0.35 and t - ip >= 30 and 0.95 * peak <= h[t] <= 1.10 * peak:
            out.append((t, True))
    return out


def main():
    syms = []
    for f in ("sp500.txt", "nasdaq100.txt"):
        for s in read_symbol_lines((ROOT / "universe" / f).read_text()):
            s = normalize_us_symbol(s)
            if s not in syms:
                syms.append(s)
    prov = YFinanceProvider(cache_dir=ROOT / "cache" / "backtest", cache_format="parquet", batch_size=40)
    rng = np.random.default_rng(7)
    trades, rand = [], []
    stop_pool = {}
    t0 = time.time()
    arrays = {}
    for i, sym in enumerate(syms, 1):
        try:
            df = prov.fetch_ohlcv(sym, "1d", lookback_days=2400)
        except Exception:
            continue
        if df is None or len(df) < 400:
            continue
        di = compute_indicators(df, CONFIG)
        a = {k: di[k].to_numpy(float) for k in ("open", "high", "low", "close", "volume", "ema9", "ema21", "ema50",
                                                 "ema200", "atr14")}
        a["dates"] = di.index
        arrays[sym] = a
        for setup in ("BASE", "PLAIN", "VOLEV"):
            arms = arm_days(a, setup)
            for k in (9, 21):
                for trig in ("touch", "confirm"):
                    sigs = {}
                    for t, up in arms:
                        res = pullback_trigger(a, t + 1, t, k, trig, setup, ev_low=a["low"][t] if setup == "VOLEV" else None)
                        if res is None:
                            continue
                        ei, entry, stop = res
                        if ei < len(a["open"]) and entry > stop > 0 and ei not in sigs:
                            sigs[ei] = (entry, stop, up, t)
                    var = f"{setup} | {k} EMA | {trig}"
                    for ename, edef in EXITS.items():
                        busy = -1
                        for ei in sorted(sigs):
                            if ei <= busy:
                                continue
                            entry, stop, up, t = sigs[ei]
                            out = simulate(a, ei, entry, stop, edef, intraday_entry=(trig == "touch"))
                            if out is None:
                                continue
                            px, j = out
                            busy = j
                            pct = (px / entry - 1 - COST) * 100
                            r = (px - entry) / (entry - stop) - entry * COST / (entry - stop)
                            trades.append((var, setup, k, trig, ename, sym, a["dates"][ei], up, pct, r, j - ei + 1,
                                           (entry - stop) / entry * 100))
                    for entry, stop, _, _ in sigs.values():
                        stop_pool.setdefault(var, []).append((entry - stop) / entry)
        if i % 100 == 0:
            print(f"  {i}/{len(syms)} symbols, {time.time() - t0:.0f}s", flush=True)

    # Random next-open entries in uptrending stocks, stop distance drawn from each variant's own stops.
    names = list(arrays)
    for var, pool in stop_pool.items():
        pool = np.array(pool)
        for _ in range(4000):
            a = arrays[names[rng.integers(len(names))]]
            c = a["close"]
            ok = np.flatnonzero((c > a["ema50"]) & (a["ema50"] > a["ema200"]))
            ok = ok[(ok > 210) & (ok < len(c) - 2)]
            if not len(ok):
                continue
            t = int(rng.choice(ok))
            entry = a["open"][t + 1]
            stop = entry * (1 - float(rng.choice(pool)))
            for ename, edef in EXITS.items():
                out = simulate(a, t + 1, entry, stop, edef)
                if out is None:
                    continue
                px, j = out
                rand.append((var, ename, a["dates"][t + 1], (px / entry - 1 - COST) * 100,
                             (px - entry) / (entry - stop) - entry * COST / (entry - stop)))

    d = pd.DataFrame(trades, columns=["var", "setup", "ema", "trig", "exit", "symbol", "date", "uptrend", "pct", "r",
                                      "days", "stop_pct"])
    rd = pd.DataFrame(rand, columns=["var", "exit", "date", "pct", "r"])
    d.to_pickle(ROOT / "reports" / "pullback_trades.pkl")
    rd.to_pickle(ROOT / "reports" / "pullback_random.pkl")

    def stats(x):
        if x.empty:
            return None
        p = x.pct.sort_values(ascending=False)
        wins, losses = x.pct[x.pct > 0].sum(), -x.pct[x.pct <= 0].sum()
        return dict(n=len(x), win=(x.pct > 0).mean() * 100, avg=x.pct.mean(), med=x.pct.median(),
                    no_top=p.iloc[len(p) // 100:].mean(), r=x.r.mean(), pf=wins / losses if losses > 0 else np.inf,
                    days=x.days.mean() if "days" in x else np.nan)

    lines = ["# Pullback setups backtest (daily, S&P 500 + Nasdaq-100)", "",
             "Avg % is per trade after 5 bps costs. 'w/o top 1%' drops the best 1% of trades. "
             "Random = next-open entries on random uptrend days with the same stop distances and exit.", ""]
    for ename in EXITS:
        lines += [f"## Exit: {ename}", "",
                  "| Setup | Trades | Win | Avg % | Median % | Avg % w/o top 1% | Avg R | PF | Days | Stop | "
                  "Before 2024: win / avg % | 2024 on: win / avg % | Random: win / avg % |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for var in sorted(d["var"].unique(), key=lambda v: (["BASE", "VOLEV", "PLAIN"].index(v.split(" |")[0]), v)):
            for label, x in ((var, d[(d["var"] == var) & (d.exit == ename)]),
                             (var + " | uptrend only", d[(d["var"] == var) & (d.exit == ename) & d.uptrend])
                             if var.startswith("VOLEV") else (None, None)):
                if label is None:
                    continue
                s = stats(x)
                if s is None:
                    continue
                tu, ch = stats(x[x.date < SPLIT]), stats(x[x.date >= SPLIT])
                rr = stats(rd[(rd["var"] == var) & (rd.exit == ename)].assign(days=np.nan))
                fmt = lambda q: f"{q['win']:.0f}% / {q['avg']:+.2f}%" if q else "-"
                lines.append(f"| {label} | {s['n']} | {s['win']:.0f}% | {s['avg']:+.2f}% | {s['med']:+.2f}% | "
                             f"{s['no_top']:+.2f}% | {s['r']:+.3f} | {s['pf']:.2f} | {s['days']:.0f} | "
                             f"{x.stop_pct.median():.1f}% | {fmt(tu)} | {fmt(ch)} | {fmt(rr)} |")
        lines.append("")
    text = "\n".join(lines)
    (ROOT / "reports" / "pullbacks_report.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
