"""Universe and the four setup gates, as pure vectorised functions (no network, no ticker names).

compute(P) takes a dict of date x symbol frames; the value on day t uses bars up to t only. To judge day D, read the row of the last
completed day BEFORE D (snapshot). Never pass today's partial bar.
"Stated" = a number the method's author gives in public. "Ours" = our choice, see README.md.
"""
import numpy as np
import pandas as pd

PARAMS = dict(
    # universe: the shared base of the published momentum scan, STATED except the ATR minimum (stated: 4%, lowered to 3% by choice)
    price_min=3.0, atr_pct_min=3.0, vol_min=750e3, dollar_min=1e6, vol_len=20, atr_len=14,
    # trend
    fast=9, mid=21, slow=50,       # 9 EMA above 21 EMA is OURS
    cloud=0.5,                     # STATED cloud = 50 EMA +/- 0.5 ATR. "Not below the cloud" is OURS (stated: above it)
    # momentum
    move_min=20.0,                 # STATED 20%
    move_days=30,                  # OURS
    # base
    pull_max=10, pull_min=3,       # STATED 3-10 day pullback; counting the day of the high as day 1 is OURS
    close_high_days=5,             # OURS: yesterday's close is not the highest close of 5 days
    tight_days=3, tight_atr=1.0,   # STATED "tight closes" without a number; numbers OURS
    # contraction
    range_days=3,                  # STATED: 3-day average range < ATR14, yesterday's range < ATR14
    atr_fast=3,                    # STATED: ATR(3) declining
    atr_fast_back=3,               # OURS: lower than 3 days earlier
)
GATES = ('trend', 'momentum', 'base', 'contraction')
FIELDS = ('open', 'high', 'low', 'close', 'volume')


def align(P):
    """Each symbol's own trading days pushed to the bottom, so a halt or a missing day does not blank every average that spans it.
    -> (aligned frames, function that puts a result back on calendar days)."""
    has = P['close'].notna().values
    order = np.argsort(has, axis=0, kind='stable')              # missing days first, then the bars in date order
    like = P['close']
    take = lambda x: pd.DataFrame(np.take_along_axis(x.values, order, axis=0), index=like.index, columns=like.columns)

    def back(x):
        out = np.zeros_like(x.values)
        np.put_along_axis(out, order, x.values, axis=0)
        y = pd.DataFrame(out, index=like.index, columns=like.columns)
        return y & has if out.dtype == bool else y.where(has)
    return {k: take(x) for k, x in P.items()}, back


def rma(x, n):
    return x.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def ema(x, n):
    return x.ewm(span=n, adjust=False, min_periods=n).mean()


def true_range(P):
    pc = P['close'].shift().fillna(P['close'])
    return (np.maximum(P['high'], pc) - np.minimum(P['low'], pc)).where(P['close'].notna())


def best_move(high, low, n):
    """Largest % rise from a low to a high on the same or a later day, both inside the last n days."""
    H, L = high.values, low
    best = np.full(H.shape, -np.inf)
    for k in range(n):                              # high k days ago, lowest low of the n-k days ending there
        lo = L.rolling(n - k, min_periods=1).min().values
        r = np.full(H.shape, np.nan)
        r[k:] = H[:len(H) - k] / lo[:len(H) - k] - 1
        best = np.fmax(best, r)
    best[:n - 1] = np.nan
    return pd.DataFrame(best * 100, index=high.index, columns=high.columns).where(high.notna())


def days_since_high(high, n):
    """0 = the highest high of the last n days was made on the day itself (first one wins a tie)."""
    x = np.stack([high.shift(k).values for k in range(n - 1, -1, -1)])
    bad = np.isnan(x).any(axis=0)
    ago = n - 1 - np.argmax(np.where(np.isnan(x), -np.inf, x), axis=0).astype(float)
    ago[bad] = np.nan
    return pd.DataFrame(ago, index=high.index, columns=high.columns)


def compute(P, params=None):
    p = {**PARAMS, **(params or {})}
    P, back = align(P)
    h, l, c, v = P['high'], P['low'], P['close'], P['volume']
    tr = true_range(P)
    atr, rng = rma(tr, p['atr_len']), h - l
    G = dict(price=c, atr=atr, atr_pct=100 * atr / c, avg_volume=v.rolling(p['vol_len']).mean(),
             avg_dollar=(v * c).rolling(p['vol_len']).mean())
    G['universe'] = ((c > p['price_min']) & (G['atr_pct'] > p['atr_pct_min']) & (G['avg_volume'] > p['vol_min'])
                     & (G['avg_dollar'] > p['dollar_min']))
    ef, em, es = ema(c, p['fast']), ema(c, p['mid']), ema(c, p['slow'])
    G['fast_mid'], G['mid_slow'] = (ef - em) / atr, (em - es) / atr
    G['trend'] = (G['fast_mid'] > 0) & (G['mid_slow'] > -p['cloud'])
    G['move'] = best_move(h, l, p['move_days'])
    G['momentum'] = G['move'] >= p['move_min']
    G['pull_days'] = days_since_high(h, p['pull_max']) + 1
    G['below_close_high'] = c.rolling(p['close_high_days']).max() - c
    G['close_spread'] = (c.rolling(p['tight_days']).max() - c.rolling(p['tight_days']).min()) / atr
    G['base'] = (G['pull_days'] >= p['pull_min']) & (G['below_close_high'] > 0) & (G['close_spread'] < p['tight_atr'])
    a3 = rma(tr, p['atr_fast'])
    G['range_avg'], G['range_last'] = rng.rolling(p['range_days']).mean() / atr, rng / atr
    G['atr_fast_change'] = a3 / a3.shift(p['atr_fast_back']) - 1
    G['contraction'] = (G['range_avg'] < 1) & (G['range_last'] < 1) & (G['atr_fast_change'] < 0)
    G['setup'] = G['universe'] & G['trend'] & G['momentum'] & G['base'] & G['contraction']
    return {k: back(x) for k, x in G.items()}


def snapshot(G, date, params=None):
    """The universe on one completed day, with a plain-English note per gate."""
    p = {**PARAMS, **(params or {})}
    d = pd.DataFrame({k: x.loc[pd.Timestamp(date)] for k, x in G.items()})
    d = d[d.universe.astype(bool)].copy()
    mk = lambda ok: 'ok' if ok else 'NO'
    n = {g: [] for g in GATES}
    for r in d.itertuples():
        n['trend'].append(
            f"{p['fast']} EMA {abs(r.fast_mid):.1f} ATR {'above' if r.fast_mid > 0 else 'below'} {p['mid']} EMA ({mk(r.fast_mid > 0)}); "
            f"{p['mid']} EMA {abs(r.mid_slow):.1f} ATR {'above' if r.mid_slow > 0 else 'below'} {p['slow']} EMA ({mk(r.mid_slow > -p['cloud'])})")
        n['momentum'].append(f"Best move in {p['move_days']} days {r.move:.0f}%, needs {p['move_min']:.0f}% ({mk(r.momentum)})")
        n['base'].append(
            f"Day {r.pull_days:.0f} since the {p['pull_max']}-day high (high = day 1), needs {p['pull_min']}+ ({mk(r.pull_days >= p['pull_min'])}); "
            f"close {'below' if r.below_close_high > 0 else 'at'} the {p['close_high_days']}-day closing high ({mk(r.below_close_high > 0)}); "
            f"last {p['tight_days']} closes within {r.close_spread:.1f} ATR ({mk(r.close_spread < p['tight_atr'])})")
        n['contraction'].append(
            f"{p['range_days']}-day range {r.range_avg:.2f} ATR ({mk(r.range_avg < 1)}); last day {r.range_last:.2f} ATR ({mk(r.range_last < 1)}); "
            f"ATR({p['atr_fast']}) {100 * r.atr_fast_change:+.0f}% in {p['atr_fast_back']} days ({mk(r.atr_fast_change < 0)})")
    for g in GATES:
        d['note_' + g] = n[g]
    return d
