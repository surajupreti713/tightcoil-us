"""Live columns as pure functions (no network, no files, no ticker names).

today    dict(open, high, low, price): regular hours only
hist     dict of 1-D arrays open/high/low/close/volume: COMPLETED days before today, oldest first
volume   regular-hours shares so far; traded = share of the minutes so far that had a trade (0-1)
profile  2-D array, one row per completed day, 78 columns: volume of each 5-minute bar from 09:30
Percentages are plain numbers (91 = 91%). None = cannot be computed.
"""
import numpy as np

CLOSE_MIN, BODY_MIN, RANGE_MIN = 70.0, 100.0, 70.0
ATR_LEN, VOL_LEN = 10, 20
SESSION = 390
THIN, ACTIVE = 0.55, 0.75  # share of minutes with a trade: up to THIN the shared volume curve is used, from ACTIVE the name's own profile, a mix between
BLOCK_MULT = 50.0         # a minute above 50x the median traded minute is a feed error (running total in one bar) and left out

# Cumulative share of a full day's volume at 09:30, 09:35 .. 16:00, for names that trade too rarely for a profile of their own.
# Median of 23 mixed names over 20 days. The whole universe gives a lower share (0.134 instead of 0.171 at 10:25); see README.md.
CURVE = [0.0, 0.0349, 0.0511, 0.0659, 0.0795, 0.0933, 0.1077, 0.1225, 0.136, 0.1458, 0.1609, 0.1705, 0.1794, 0.2004,
    0.212, 0.229, 0.2423, 0.251, 0.2621, 0.2718, 0.2828, 0.2913, 0.2987, 0.3061, 0.3139, 0.3245, 0.3362, 0.3436,
    0.3505, 0.36, 0.3671, 0.3769, 0.3857, 0.3945, 0.4024, 0.4084, 0.4139, 0.4195, 0.4276, 0.4364, 0.4422, 0.4476,
    0.4536, 0.4595, 0.4667, 0.4723, 0.4782, 0.4852, 0.4907, 0.4987, 0.5057, 0.5115, 0.5176, 0.5226, 0.5282,
    0.5359, 0.5452, 0.5517, 0.5582, 0.5644, 0.5707, 0.5803, 0.5871, 0.5932, 0.5997, 0.6072, 0.6163, 0.6253,
    0.6334, 0.6418, 0.6526, 0.6647, 0.6779, 0.6968, 0.7098, 0.7233, 0.7406, 0.771, 0.8508]


def _f(x):
    return None if x is None or not np.isfinite(x) else float(x)


def close_pct(price, high, low):
    return _f(100 * (price - low) / (high - low)) if high > low else None


def bar_ratios(today, hist, red_body_zero=True):
    """% above yesterday's high; body and range as % of yesterday's. A red candle has made no upward body, so it counts as 0."""
    pb = abs(hist['close'][-1] - hist['open'][-1])
    pr = hist['high'][-1] - hist['low'][-1]
    move = today['price'] - today['open']
    body = max(move, 0.0) if red_body_zero else abs(move)
    rng = today['high'] - today['low']
    ratio = lambda x, y: 100 * x / y if y > 0 else (999.0 if x > 0 else 0.0)
    return 100 * (today['price'] / hist['high'][-1] - 1), ratio(body, pb), ratio(rng, pr)


def progress(above, close, body, rng):
    """1/3 fixed + 1/6 per trigger. Above-high is all or nothing, the others earn partial credit. 100 only when all four pass."""
    close = 0.0 if close is None else close
    parts = ((close, CLOSE_MIN), (body, BODY_MIN), (rng, RANGE_MIN))
    miss = (0 if above > 0 else 1) + sum(max(0.0, 1 - v / m) for v, m in parts)
    if above > 0 and all(v >= m for v, m in parts):
        return 100
    return min(round(100 * (1 - miss / 6)), 99)


def waiting_on(above, close, body, rng):
    if above <= 0:
        return 'Above prev high'
    for name, v, m in (('Close', close or 0.0, CLOSE_MIN), ('Body', body, BODY_MIN), ('Range', rng, RANGE_MIN)):
        if v < m:
            return f'{name} {v:.0f}% / {m:.0f}%'
    return ''


def lod_pct(today, hist, n=ATR_LEN):
    """(price - low) / simple mean of the last n true ranges, today's bar being the n-th."""
    if len(hist['close']) < n:
        return None
    h, l = np.append(hist['high'][-(n - 1):], today['high']), np.append(hist['low'][-(n - 1):], today['low'])
    pc = hist['close'][-n:]
    atr = (np.maximum(h, pc) - np.minimum(l, pc)).mean()
    return _f(100 * (today['price'] - today['low']) / atr) if atr > 0 else None


def volume_curve(profiles, day_volumes, n=VOL_LEN):
    """Median over many names of the cumulative share of full daily volume, one value per 5 minutes."""
    c = [np.cumsum(np.nansum(p[-n:], axis=0)) / np.sum(v[-n:]) for p, v in zip(profiles, day_volumes) if len(p) >= n and np.sum(v[-n:]) > 0]
    return [0.0] + [float(x) for x in np.maximum.accumulate(np.median(c, axis=0))]


def drop_blocks(minutes):
    """Only for a replay from 1-minute bars; live volume comes from the quote, which has no such errors."""
    m = np.asarray(minutes, float)
    pos = m[m > 0]
    if len(pos) < 10:
        return m
    bad = m > BLOCK_MULT * np.median(pos)
    bad[np.argmax(m > 0)] = False        # the first minute that trades holds the opening auction, not a block
    return np.where(bad, 0.0, m)


def repair_slots(v, total):
    """Yahoo's intraday bars sometimes carry the whole day's running volume in one bar. Rows whose bars add up to more than the day's
    true volume lose their largest bars (never the opening one) until they fit. v: day x slot, total: one value per day."""
    v = np.nan_to_num(np.array(v, float))
    for row, t in zip(v, total):
        while t > 0 and row.sum() > 1.02 * t and row[1:].max() > 0:
            row[1 + np.argmax(row[1:])] = 0.0
    return v


def rvol_live(volume, traded, elapsed, day_volume, profile=None, curve=CURVE):
    """Volume so far / 20-day normal volume by this minute. traded None = not measured, the name's own profile is used."""
    elapsed = min(elapsed, SESSION)
    if volume is None or elapsed <= 0 or len(day_volume) < VOL_LEN:
        return None
    at = lambda cum: np.interp(elapsed / 5, np.arange(len(cum)), cum)
    shared = at(np.mean(day_volume[-VOL_LEN:]) * np.asarray(curve))
    own = at(np.concatenate([[0.0], np.cumsum(profile[-VOL_LEN:].mean(axis=0))])) if profile is not None and len(profile) >= VOL_LEN else None
    w = 0.0 if own is None else 1.0 if traded is None else float(np.clip((traded - THIN) / (ACTIVE - THIN), 0, 1))
    base = shared if w == 0 else w * own + (1 - w) * shared
    return _f(volume / base) if base > 0 else None


def rvol_day(volume, day_volume):
    """A finished day: full volume / 20-day average before it."""
    base = np.mean(day_volume[-VOL_LEN:]) if volume is not None and len(day_volume) >= VOL_LEN else 0
    return _f(volume / base) if base > 0 else None


def grade(rv, prog, hist):
    """Our own 0-100 grade: 50 volume (full at 1.5x) + 25 trend (7-day / 65-day average, 1.0 to 1.5) + 25 progress (50 to 100)."""
    c = hist['close']
    if rv is None or prog is None or len(c) < 65:
        return None
    u = lambda v: float(np.clip(v, 0, 1))
    return round(50 * u(rv / 1.5) + 25 * u((c[-7:].mean() / c[-65:].mean() - 1) / 0.5) + 25 * u((prog - 50) / 50))


def columns(today, hist, rv, red_body_zero=True):
    c = close_pct(today['price'], today['high'], today['low'])
    above, body, rng = bar_ratios(today, hist, red_body_zero)
    p = progress(above, c, body, rng)
    return dict(grade=grade(rv, p, hist), progress=p, rvol=rv, close_pct=c, lod_pct=lod_pct(today, hist), waiting=waiting_on(above, c, body, rng),
                above_pct=above, body_pct=body, range_pct=rng, chg_pct=100 * (today['price'] / hist['close'][-1] - 1))
