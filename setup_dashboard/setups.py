"""Which of the four setups a stock is in after a given day. Port of the classification in tradingview/momentum_breakout.pine
(same rules and default inputs). First match wins: Delayed entry, Springboard, In base, Pullback; '' if none fits."""
import numpy as np

GAP_VOL_LEN = 20
GAP_BIG = (10.0, 2.0)            # opens up at least %, volume x average
GAP_RUN = (3.0, 10.0, 1.5)       # opens up at least %, closes up at least %, volume x average
BOX_MIN, BOX_MAX, TIGHT = 3, 10, 0.6
TRIG_MAX, TRIG_TIGHT = 3, 0.4
DELAYED_DAYS, SPRING_DAYS, SPRING_FLAT = 7, 40, 1.0
CLOUD, TI_MIN = 0.5, 1.05
BASE_MIN, BASE_MAX, BASE_WIDE, BASE_EXTRA = 10, 60, 2.5, 3
MAX_PULL, EMA_DEEP = 2, 1.0


def _sma(x, n):
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        out[n - 1:] = np.lib.stride_tricks.sliding_window_view(x, n).mean(axis=1)
    return out


def _smooth(x, n, alpha):
    """Exponential average that starts from the plain average of the first n values, as Pine does."""
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        p = out[n - 1] = x[:n].mean()
        for t in range(n, len(x)):
            p = out[t] = alpha * x[t] + (1 - alpha) * p
    return out


def _run(c, h, t, lo, hi, width):
    """Longest run of days ending at t whose closes stay within width -> (days, highest high), (0, nan) if shorter than lo."""
    top = bot = c[t]
    days, high = 0, h[t]
    for i in range(min(hi, t + 1)):
        top, bot = max(top, c[t - i]), min(bot, c[t - i])
        if not top - bot <= width:
            break
        days, high = i + 1, max(high, h[t - i])
    return (days, high) if days >= lo else (0, np.nan)


def names(o, h, l, c, v, last=1):
    """Setup name as of the close of each of the last `last` days (for an entry on the following day)."""
    o, h, l, c, v = (np.asarray(x, float) for x in (o, h, l, c, v))
    n = len(c)
    if n < 2:
        return [''] * min(last, n)
    pc = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h, pc) - np.minimum(l, pc)
    tr[0] = h[0] - l[0]
    atr = _smooth(tr, 14, 1 / 14)
    e9, e21, e50 = (_smooth(c, k, 2 / (k + 1)) for k in (9, 21, 50))
    ratio = _sma(c, 7) / _sma(c, 65)
    vol = np.concatenate([[np.nan], _sma(v, GAP_VOL_LEN)[:-1]])
    age, gap_high, gap_prev, gap_low = None, np.nan, np.nan, np.nan
    on = pulling = False
    trend_high, pulls, out = np.nan, 0, []
    for t in range(n):
        up, day = 100 * (o[t] / pc[t] - 1), 100 * (c[t] / pc[t] - 1)
        if t and ((up >= GAP_BIG[0] and v[t] >= GAP_BIG[1] * vol[t]) or (up >= GAP_RUN[0] and day >= GAP_RUN[1] and v[t] >= GAP_RUN[2] * vol[t])):
            age, gap_high, gap_prev, gap_low = 0, h[t], pc[t], c[t]
        elif age is not None:
            age, gap_low = age + 1, min(gap_low, c[t])
        starts = not on and (e21[t] > e50[t] + CLOUD * atr[t] or ratio[t] >= TI_MIN)
        on = bool(starts or (on and (e21[t] >= e50[t] or ratio[t] >= TI_MIN)))
        new_high = on and (starts or h[t] > trend_high)
        trend_high = h[t] if new_high else trend_high if on else np.nan
        if starts or not on:
            pulls, pulling = 0, False
        if new_high:
            pulling = False
        elif on and not pulling and l[t] <= e21[t]:
            pulls, pulling = pulls + 1, True
        if t < n - last:
            continue
        a = atr[t]
        box, _ = _run(c, h, t, BOX_MIN, BOX_MAX, TIGHT * a)
        near, near_high = _run(c, h, t, 2, TRIG_MAX, TRIG_TIGHT * a)
        base, base_high = _run(c, h, t, BASE_MIN, BASE_MAX, BASE_WIDE * a)
        trigger = near_high if near else h[t]
        held = age is not None and gap_low > gap_prev
        if held and age + 1 <= DELAYED_DAYS:
            out.append('Delayed entry')
        elif held and age + 1 <= SPRING_DAYS and box and trigger < gap_high and abs(e9[t] - e21[t]) <= SPRING_FLAT * a:
            out.append('Springboard')
        elif on and box and base >= max(BASE_MIN, box + BASE_EXTRA) and trigger < base_high:
            out.append('In base')
        elif on and pulling and pulls <= MAX_PULL and c[t] >= e21[t] - EMA_DEEP * a:
            out.append('Pullback')
        else:
            out.append('')
    return out
