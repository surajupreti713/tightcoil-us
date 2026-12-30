"""Offline tests on made-up data: python -m pytest test_engine.py (or: python test_engine.py)."""
import http.client
import json
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import engine as E
import formulas as F
import gates
import market
import server
import setups
import yahoo

E.download_weeklys = lambda: sorted(walk().symbol.unique())      # no network in tests; every made-up stock has weekly options
DAY = date(2026, 12, 30)
PREV = date(2026, 12, 29)
NOW = datetime(2026, 12, 30, 10, 25, tzinfo=market.ET)


def sessions(n, last=PREV):
    out = [last]
    while len(out) < n:
        out.append(market.previous(out[-1]))
    return out[::-1]


def walk(names=40, days=200, seed=3, last=PREV):
    """Long daily table of random stocks that pass the universe filters."""
    r, out = np.random.default_rng(seed), []
    for i in range(names):
        c = 20 * np.exp(np.cumsum(r.normal(0.002, 0.03, days)))
        o = c * np.exp(r.normal(0, 0.01, days))
        h, l = np.maximum(o, c) * (1 + r.uniform(0.005, 0.03, days)), np.minimum(o, c) * (1 - r.uniform(0.005, 0.03, days))
        out.append(pd.DataFrame(dict(date=pd.to_datetime(sessions(days, last)), symbol=f'T{chr(65 + i // 26)}{chr(65 + i % 26)}',
                                     open=o, high=h, low=l, close=c, volume=r.uniform(1e6, 3e6, days))))
    return pd.concat(out, ignore_index=True)


class FakeYahoo:
    """Serves the made-up table. scale: Yahoo's history is on a new price scale. quote_scale: today's quotes are. splits: Yahoo reports a split
    today with this price factor."""

    def __init__(self, table, scale=None, quote_scale=None, quote_time=None, quotes_show=None, splits=None):
        self.t, self.scale, self.quote_scale, self.quote_time, self.asked = table, scale or {}, quote_scale or {}, quote_time, []
        self.splits = splits or {}
        self.quotes_show = quotes_show                  # a finished day whose bar the quotes carry
        self.edit, self.fail = lambda quotes: quotes, set()     # intervals for which every request fails

    def get(self, jobs, on_batch=None, **kw):
        out = {}
        for s, interval, p1, p2 in jobs:
            self.asked.append((s, interval))
            if interval in self.fail:
                out[s] = dict(status='error', at=0)
                continue
            d = self.t[self.t.symbol == s]
            ts = np.array([E.stamp(x.date(), market.OPEN) for x in d.date])
            d, f = d[(ts >= p1) & (ts < p2)], self.scale.get(s, 1)
            res = dict(status='ok', at=0, meta={}, ts=[E.stamp(x.date(), market.OPEN) for x in d.date], volume=list(d.volume / f), **{k: list(d[k] * f) for k in E.PRICE})
            if s in self.splits:
                res['splits'] = [(E.stamp(DAY, market.OPEN), self.splits[s])]
            if interval != '1d':
                res = {**res, 'ts': [], **{k: [] for k in (*E.PRICE, 'volume')}}
                n, step = (78, 300) if interval == '5m' else (55, 60)
                for x in d.itertuples() if interval == '5m' else [0]:
                    t0 = E.stamp(x.date.date() if interval == '5m' else DAY, market.OPEN)
                    res['ts'] += [t0 + step * i for i in range(n)]
                    for k in E.PRICE:
                        res[k] += [10.0] * n
                    res['volume'] += [x.volume / 78 if interval == '5m' else 1000] * n
            out[s] = res if res['ts'] else dict(status='empty', at=0)
        good = {s: r for s, r in out.items() if r['status'] != 'error'}
        if on_batch and good:
            on_batch(good)
        return out

    def quotes(self, syms):
        out, show = {}, self.quotes_show
        for s in syms:
            f = self.quote_scale.get(s, 1)
            if show:
                d = self.t[(self.t.symbol == s) & (self.t.date <= pd.Timestamp(show))].iloc[-2:]
                (_, p), (_, x) = d.iterrows()
                bar, when = dict(price=x.close * f, open=x.open * f, high=x.high * f, low=x.low * f, volume=x.volume / f, prev_close=p.close * f), E.stamp(show, market.OPEN) + 23400
            else:
                c = float(self.t[(self.t.symbol == s) & (self.t.date <= pd.Timestamp(PREV))].close.iloc[-1]) * f
                bar, when = dict(price=1.04 * c, open=c, high=1.05 * c, low=0.99 * c, volume=5e5 / f, prev_close=c), E.stamp(DAY, datetime(2026, 1, 1, 10, 24).time())
            out[s] = dict(**bar, time=self.quote_time or when, name=s + ' Inc.', avg10=1e6, avg90=1e6)
        return self.edit(out), 0


def make(table=None, cached=None, **kw):
    table = walk() if table is None else table
    folder = Path(tempfile.mkdtemp())
    if cached is not None:
        cached.to_parquet(folder / 'daily.parquet', index=False)
    names = sorted(table.symbol.unique())
    pd.DataFrame(dict(symbol=names, name=names, yf=names, exch='NYSE')).to_csv(folder / 'pool.csv', index=False)
    return E.Engine(folder, FakeYahoo(table, **kw))


# ---------- formulas ----------
def hist(o, h, l, c, v=1e6, n=80):
    return {k: np.array([x] * n, float) for k, x in zip(('open', 'high', 'low', 'close', 'volume'), (o, h, l, c, v))}


def test_progress_and_waiting():
    assert F.progress(1, 90, 200, 100) == 100 and F.waiting_on(1, 90, 200, 100) == ''
    assert F.progress(-1, 90, 200, 100) == 83 and F.waiting_on(-1, 0, 0, 0) == 'Above prev high'
    assert F.progress(1, 57, 200, 100) == 97 and F.waiting_on(1, 57, 200, 100) == 'Close 57% / 70%'
    assert F.progress(1, 69.9, 200, 100) == 99                     # never 100 while something is missing
    assert F.progress(1, 92, 9, 100) == 85 and F.waiting_on(1, 92, 9, 100) == 'Body 9% / 100%'
    assert F.progress(-1, None, 0, 0) == 33


def test_bar_columns():
    h = hist(10, 11, 9, 10.5)
    up = F.columns(dict(open=10.5, high=12, low=10, price=11.5), h, 1.5)
    assert abs(up['close_pct'] - 75) < 1e-9 and abs(up['body_pct'] - 200) < 1e-9 and abs(up['range_pct'] - 100) < 1e-9
    assert abs(up['lod_pct'] - 75) < 1e-9 and up['progress'] == 100
    red = dict(open=11.9, high=12, low=10, price=11.5)
    assert F.columns(red, h, 1)['body_pct'] == 0 and F.columns(red, h, 1, red_body_zero=False)['body_pct'] > 70
    flat = F.columns(dict(open=11, high=11, low=11, price=11), h, None)
    assert flat['close_pct'] is None and flat['grade'] is None and flat['progress'] is not None


def test_rvol():
    vol, prof = np.full(20, 7800.0), np.full((20, 78), 100.0)
    assert abs(F.rvol_live(2200, 1.0, 55, vol, prof) - 2) < 1e-9
    assert abs(F.rvol_live(2250, 1.0, 56.25, vol, prof) - 2) < 1e-9          # part of a 5-minute slot
    thin, mixed = F.rvol_live(2200, 0.3, 55, vol, prof), F.rvol_live(2200, 0.65, 55, vol, prof)
    assert thin < mixed < 2 and abs(F.rvol_live(2200, 0.551, 55, vol, prof) / thin - 1) < 0.01 and abs(F.rvol_live(2200, 0.749, 55, vol, prof) / 2 - 1) < 0.01
    assert abs(thin - 2200 / (7800 * F.CURVE[11])) < 1e-9
    assert F.rvol_live(2200, 1.0, 0, vol, prof) is None and F.rvol_day(7800, vol[:5]) is None and F.rvol_day(7800, vol) == 1
    bad = prof[:2].copy()
    bad[0, 40] = 4000                                                        # running total reported as one bar
    fixed = F.repair_slots(bad, [7800, 7800])
    assert fixed[0, 40] == 0 and fixed[0].sum() == 7700 and (fixed[1] == 100).all()
    m = np.full(30, 100.0)
    m[0], m[2], m[20] = 0, 9000, 9000
    assert F.drop_blocks(m)[20] == 0 and F.drop_blocks(m)[2] == 9000 - 9000   # neither is the first traded minute
    m[1] = 9000
    assert F.drop_blocks(m)[1] == 9000                                       # the first traded minute is the opening auction


# ---------- gates and names ----------
def test_no_lookahead_in_gates_and_names():
    t = walk(60)
    P = lambda d: {k: d.pivot(index='date', columns='symbol', values=k) for k in gates.FIELDS}
    days = sorted(t.date.unique())
    for cut in (days[-1], days[-20], days[-55]):
        full, part = gates.snapshot(gates.compute(P(t)), cut), gates.snapshot(gates.compute(P(t[t.date <= cut])), cut)
        pd.testing.assert_frame_equal(full, part)
    x = t[t.symbol == 'TAA']
    a = [x[k].to_numpy() for k in ('open', 'high', 'low', 'close', 'volume')]
    whole = setups.names(*a, last=100)
    assert [setups.names(*(k[:len(x) - i] for k in a))[-1] for i in range(100)][::-1] == whole


def test_rows_ignore_later_days():
    t = walk(60)
    d = sessions(200)[-10]
    a = E.build(E.History(t), d)
    changed = t.copy()
    changed.loc[changed.date > pd.Timestamp(d), E.PRICE] *= 3
    b = E.build(E.History(changed), d)
    drop = lambda rows: [{k: v for k, v in r.items()} for r in rows]
    assert len(a) > 20 and drop(a) == drop(b)
    today = t.copy()
    today.loc[today.date == pd.Timestamp(d), [*E.PRICE, 'volume']] *= 5       # the scanned day may change live columns, never the setup
    c = {r['symbol']: r for r in E.build(E.History(today), d)}
    assert all(c[r['symbol']]['gates'] == r['gates'] and c[r['symbol']]['setup_name'] == r['setup_name'] for r in a)


def test_gap_in_one_name():
    t = walk(30)
    t = t[~((t.symbol == 'TAB') & (t.date == pd.Timestamp(sessions(200)[-6])))]
    G = E.History(t).G
    assert G['avg_volume']['TAB'].iloc[-1] > 0 and np.isnan(G['price']['TAB'].iloc[-6])


# ---------- time of day ----------
def test_phases_and_calendar():
    at = lambda *a: market.phase(datetime(*a, tzinfo=market.ET))
    assert at(2026, 12, 30, 9, 29) == (PREV, 'done') and at(2026, 12, 30, 9, 30) == (DAY, 'open')
    assert at(2026, 12, 30, 16, 5) == (DAY, 'settling') and at(2026, 12, 30, 16, 20) == (DAY, 'done')
    assert at(2026, 12, 24, 13, 1) == (date(2026, 12, 24), 'settling')        # half day
    assert at(2026, 12, 25, 12) == (date(2026, 12, 24), 'done') and at(2026, 12, 27, 12)[0] == date(2026, 12, 24)
    for d in ((2026, 4, 3), (2026, 7, 3), (2026, 6, 19), (2026, 11, 26), (2027, 1, 1), (2025, 1, 9), (2027, 7, 5)):
        assert not market.is_session(date(*d)), d
    assert market.is_session(date(2021, 12, 31)) and market.close_time(date(2026, 11, 27)).hour == 13


def test_before_open_live_and_after_close():
    t = walk(last=DAY)
    e = make(t)
    early = e.scan(NOW.replace(hour=8))
    assert (early['date'], early['live'], early['phase']) == ('2026-12-29', False, 'done') and e.hist.last == PREV
    live = e.scan(NOW)
    assert (live['date'], live['live']) == ('2026-12-30', True) and e.hist.last == PREV    # today's bar never enters the history early
    r = live['rows'][0]
    assert abs(r['chg_pct'] - 4) < 0.01 and r['name'].endswith(' Inc.') and r['rvol'] > 0
    assert e.dates()[:2] == ['2026-12-30', '2026-12-29'] and e.dates().count('2026-12-30') == 1
    bare = lambda rows: [{**x, 'name': ''} for x in rows]
    assert bare(e.result('2026-12-29')['rows']) == bare(early['rows']) and live['asof'].startswith('2026-12-30T10:24')
    c = e.chart(r['symbol'])
    assert c['bars'][-1][0] == '2026-12-30' and c['bars'][-1][4] == r['price'] and len(c['ma']) == len(c['bars'])
    e.yahoo.quotes_show = DAY
    done = e.scan(NOW.replace(hour=16, minute=30))
    assert (done['date'], done['phase'], done['live']) == ('2026-12-30', 'done', False) and e.hist.last == DAY
    assert {x['symbol']: x['gates'] for x in done['rows']} == {x['symbol']: x['gates'] for x in live['rows']}
    truth = t[(t.symbol == r['symbol']) & (t.date == pd.Timestamp(DAY))].close.iloc[0]
    assert abs(next(x for x in done['rows'] if x['symbol'] == r['symbol'])['price'] - truth) < 1e-3


def test_published_files():
    import export_static as X
    e, out = make(walk(last=DAY)), Path(tempfile.mkdtemp())
    read = lambda n: json.loads((out / 'data' / n).read_text())
    (out / 'data' / 'bars').mkdir(parents=True)
    (out / 'data' / 'bars' / 'GONE.json').write_text('{}')
    (out / 'data' / 'scan-2020-01-02.json').write_text('{}')
    names = sorted(e.pool())
    (e.dir / 'weeklys.json').write_text(json.dumps(dict(at=time.time(), symbols=names[1:])))     # all but one have weekly options
    live = e.scan(NOW)
    X.export(e, out)
    want = {r['symbol'] for r in live['rows'] if r['price'] > E.MIN_PRICE and r['symbol'] != names[0]}
    assert want and {r['symbol'] for r in read('scan.json')['rows']} == want
    s = read('scan.json')
    r = s['rows'][0]
    b = read(f"bars/{r['symbol']}.json")['bars']
    assert s['live'] and s['date'] == '2026-12-30' and s['dates'][0] == '2026-12-30' and len(s['dates']) == X.DATES
    assert b[-1][0] == '2026-12-29' and r['volume'] and r['price']                        # the page adds today's bar from the scan
    assert not (out / 'data' / 'scan-2026-12-30.json').exists() and not read('scan-2026-12-29.json')['live']
    assert not (out / 'data' / 'bars' / 'GONE.json').exists() and not (out / 'data' / 'scan-2020-01-02.json').exists()
    assert not X.nothing_new(s, NOW) and 'data-static' in (out / 'index.html').read_text()
    page = (out / 'index.html').read_text()
    e.yahoo.quotes_show = DAY
    evening = NOW.replace(hour=16, minute=40)
    e.scan(evening)
    X.export(e, out)
    s = read('scan.json')
    assert not s['live'] and X.nothing_new(s, evening) and read(f"bars/{r['symbol']}.json")['bars'][-1][0] == '2026-12-30'
    assert X.nothing_new(s, evening + timedelta(hours=14)) and not X.nothing_new(s, evening + timedelta(hours=17, minutes=30))
    assert (out / 'index.html').read_text() == page                                       # no commit when the page itself is unchanged


def test_weekly_options_and_exchange():
    text = 'List\n"VIX","01/06/27"\nAvailable Weeklys - Exchange Traded Products (ETFs and ETNs)\n"SPY","x"\n\nAvailable Weeklys - Equity\n'
    names = [a + b for a in 'ABCDEFGHIJKLMNOPQRST' for b in 'ABCDEFGHIJKLMNOPQRST']
    got = E.parse_weeklys(text + ''.join(f'"{s}","Some Inc"\n' for s in names))
    assert got == sorted(names) and 'SPY' not in got and 'VIX' not in got
    try:
        E.parse_weeklys(text + '"AA","Alcoa"\n')
        assert False, 'a short list must not replace a good one'
    except ValueError:
        pass
    e = make(walk(last=DAY))
    some = sorted(e.pool())[0]
    keep, E.download_weeklys = E.download_weeklys, lambda: [some]
    try:
        r = {x['symbol']: x for x in e.scan(NOW)['rows']}
        assert r and all(x['exchange'] == 'NYSE' and x['weekly'] == (s == some) for s, x in r.items())
        def down():
            raise OSError
        E.download_weeklys = down
        (e.dir / 'weeklys.json').write_text(json.dumps(dict(at=0, symbols=['OLD'])))
        e.load_weeklys()
        assert e.weeklys == {'OLD'}                       # an old list is better than none
        (e.dir / 'weeklys.json').write_text('{')
        e.weeklys = set()
        e.load_weeklys()
        assert len(e.weeklys) > 300                       # the list in the repository
    finally:
        E.download_weeklys = keep


def test_market_without_trades():
    e = make(quote_time=E.stamp(PREV, market.OPEN))
    r = e.scan(NOW)
    assert r['date'] == '2026-12-29' and not r['live'] and 'No trades reported for 2026-12-30' in r['note']


# ---------- splits ----------
def test_split_overnight_in_history():
    t = walk()
    e = make(t, cached=t[t.date < pd.Timestamp(PREV)], scale={'TAA': 0.5})      # Yahoo's whole history is on the new scale
    e.scan(NOW.replace(hour=8))
    close = lambda e, s: e.hist.bars(s, PREV)[0]['close']
    want = t[t.symbol == 'TAA'].close.to_numpy() * 0.5
    assert np.allclose(close(e, 'TAA'), want) and e.log['split_refetch'] == 1
    assert np.allclose(close(e, 'TAB'), t[t.symbol == 'TAB'].close)


def test_new_day_from_quotes():
    t = walk()
    old = t[t.date < pd.Timestamp(PREV)]
    e = make(t, cached=old, quotes_show=PREV, scale={'TAA': 0.5}, quote_scale={'TAA': 0.5})
    evening = datetime(2026, 12, 29, 18, tzinfo=market.ET)
    r = e.scan(evening)
    assert r['date'] == '2026-12-29' and e.log['daily_from_quotes'] == 39
    assert {s for s, _ in e.yahoo.asked} == {'TAA'}                              # only the split needs its own requests
    for s, f in (('TAA', 0.5), ('TAB', 1)):
        assert np.allclose(e.hist.bars(s, PREV)[0]['close'], t[t.symbol == s].close * f)
    late = make(t, cached=old[old.date < old.date.max()], quotes_show=PREV)       # two days behind: quotes cannot fill the hole
    late.scan(evening)
    assert late.log['daily_from_quotes'] == 0 and len(late.hist.bars('TAB', PREV)[0]['close']) == 200
    morning = make(t, cached=old, quotes_show=PREV)                              # next morning quotes are no longer trusted as daily bars
    morning.scan(NOW.replace(hour=8))
    assert morning.log['daily_from_quotes'] == 0 and morning.hist.last == PREV


def test_limited_refresh_keeps_progress():
    t = walk()
    e = make(t, cached=t[t.date < pd.Timestamp(PREV)])
    real = e.yahoo.get

    def limited(jobs, on_batch=None, **kw):
        if len(jobs) == 30:                                                      # the check that the day exists
            return real(jobs, on_batch)
        real(jobs[:15], on_batch)
        raise yahoo.RateLimited('Yahoo is limiting requests')
    e.yahoo.get = limited
    for left in (25, 10):
        try:
            e.scan(NOW)
            raise AssertionError('scan went on with most stocks missing')
        except E.ScanError as x:
            assert f'{left} stocks still to load' in str(x)
    r = e.scan(NOW)                                                              # the rest arrives; volume history is still limited
    assert r['live'] and all(x['rvol'] for x in r['rows'])


def test_split_today():
    plain = make()
    a = {r['symbol']: r for r in plain.scan(NOW)['rows']}
    big = [s for s in a if a[s]['price'] and plain.hist.G['avg_volume'][s].iloc[-1] > 1.8e6][:4]      # stay in the universe after 1-for-2
    same = lambda x, y: x['gates'] == y['gates'] and all(abs(x[k] - y[k]) < 0.01 for k in ('above_pct', 'body_pct', 'range_pct', 'close_pct', 'lod_pct', 'chg_pct'))
    t = plain.yahoo.t
    # Yahoo has rescaled its history (2-for-1, 10% stock dividend), or only reports the split (1-for-2), or explains nothing (57%, 10%, 2%)
    e = make(t, cached=t, scale={big[0]: 0.5, big[1]: 1 / 1.1}, splits={big[2]: 2}, quote_scale={big[0]: 0.5, big[1]: 1 / 1.1, big[2]: 2, big[3]: 0.57})
    r = {x['symbol']: x for x in e.scan(NOW)['rows']}
    assert all(same(a[s], r[s]) for s in big[:3]) and r[big[3]]['price'] is None and big[3] in e.latest['note']
    assert abs(e.hist.bars(big[0], PREV, 1)[0]['close'][0] / plain.hist.bars(big[0], PREV, 1)[0]['close'][0] - 0.5) < 1e-9      # stored
    n = len(e.yahoo.asked)
    r = {x['symbol']: x for x in e.scan(NOW)['rows']}
    assert same(a[big[2]], r[big[2]]) and not [x for x in e.yahoo.asked[n:] if x[1] == '1d']      # known now, not asked again
    e = make(t, cached=t, quote_scale={big[0]: 1 / 1.1, big[1]: 0.98, big[2]: 0.8})
    r = {x['symbol']: x for x in e.scan(NOW)['rows']}
    assert r[big[0]]['price'] is None and r[big[2]]['price'] is None                  # 0.8 is not taken for a 5-for-4 split
    assert r[big[1]]['price'] and big[1] in e.latest['note'] and 'dividend' in e.latest['note']


# ---------- bad or late data from Yahoo ----------
EVENING = datetime(2026, 12, 29, 18, tzinfo=market.ET)


def behind(**kw):
    t = walk(last=DAY)
    return t, make(t, cached=t[t.date < pd.Timestamp(PREV)], quotes_show=PREV, **kw)


def fails(e, now, text):
    try:
        e.scan(now)
    except E.ScanError as x:
        assert text in str(x), str(x)
    else:
        raise AssertionError('scan should have failed: ' + text)


def test_evening_quotes_must_be_final():
    t, e = behind()

    def edit(q):
        for s, new in (('TAA', dict(time=E.stamp(PREV, market.OPEN) + 5400, price=1.0, low=1.0)), ('TAB', dict(volume=None)), ('TAC', dict(volume=0))):
            if s in q:
                q[s].update(new)
        return q
    e.yahoo.edit = edit
    e.scan(EVENING)
    truth = t[t.date == pd.Timestamp(PREV)].set_index('symbol')
    for s in ('TAA', 'TAB', 'TAC'):
        b = e.hist.bars(s, PREV, 1)[0]
        assert np.isclose(b['close'][0], truth.close[s]) and np.isclose(b['volume'][0], truth.volume[s]) and s not in e.meta['provisional']
    t, e = behind()
    e.yahoo.edit = lambda q: {s: {**x, 'time': E.stamp(PREV, market.OPEN) + 5400} for s, x in q.items()}
    fails(e, EVENING, 'before the close')
    assert e.hist.last < PREV and not e.meta['closures']


def test_quote_bars_are_replaced_by_daily_bars():
    t, e = behind()
    e.yahoo.edit = lambda q: {s: {**x, 'volume': x['volume'] * 0.9} for s, x in q.items()}
    e.scan(EVENING)
    assert len(e.meta['provisional']) == 40
    vol = lambda: np.array([e.hist.bars(s, PREV, 1)[0]['volume'][0] for s in sorted(e.hist.pos)])
    truth = t[t.date == pd.Timestamp(PREV)].sort_values('symbol').volume.to_numpy()
    assert np.allclose(vol(), truth * 0.9)
    e.scan(EVENING.replace(hour=20))
    assert len(e.meta['provisional']) == 40                                       # not on the same evening
    e.close()
    e = E.Engine(e.dir, FakeYahoo(t))                                              # the list survives a restart
    size, E.FINAL_SLICE = E.FINAL_SLICE, 25
    try:
        e.scan(NOW)
        assert len(e.meta['provisional']) == 15
        e.scan(NOW)
        assert not e.meta['provisional'] and np.allclose(vol(), truth)
    finally:
        E.FINAL_SLICE = size


def test_unplanned_closure():
    after = date(2026, 12, 31)
    t = walk(last=after)
    t = t[t.date != pd.Timestamp(DAY)]
    e = make(t, cached=t[t.date <= pd.Timestamp(PREV)], quotes_show=PREV)
    assert e.scan(NOW)['date'] == '2026-12-29'
    n = len(e.yahoo.asked)
    assert e.scan(NOW.replace(hour=17))['date'] == '2026-12-29' and list(e.meta['closures']) == ['2026-12-30']
    assert len(e.yahoo.asked) - n <= 60 and not market.is_session(DAY) and market.previous(after) == PREV
    e.yahoo.quotes_show = None
    e.yahoo.quote_time = E.stamp(after, datetime(2026, 1, 1, 10, 24).time())
    r = e.scan(NOW.replace(day=31))
    assert r['live'] and r['date'] == '2026-12-31'
    e.yahoo.quotes_show, e.yahoo.quote_time = after, None
    assert e.scan(NOW.replace(day=31, hour=17))['date'] == '2026-12-31' and e.meta['closures'] == {'2026-12-30': True}
    e.close()
    make().close()                                                                # another folder forgets it, this one remembers
    assert market.is_session(DAY)
    E.Engine(e.dir, FakeYahoo(t)).close()
    assert not market.is_session(DAY)
    make().close()


def test_late_or_wrong_closure():
    t = walk(last=DAY)
    old = t[t.date < pd.Timestamp(PREV)]
    e = make(t, cached=old)
    real = e.yahoo.get

    def no_price_yet(jobs, on_batch=None, **kw):                                  # Yahoo lists the day but has no price for it
        out = real(jobs, **kw)
        for r in out.values():
            r['close'] = [None if ts >= E.stamp(PREV) else c for ts, c in zip(r['ts'], r['close'])]
        if on_batch:
            on_batch(out)
        return out
    e.yahoo.get = no_price_yet
    fails(e, NOW, 'no complete daily bars')
    assert len(e.yahoo.asked) <= 30 and not e.meta['closures']                    # one probe, not thousands of requests
    e.yahoo.get = real
    e.meta['closures'], _ = {'2026-12-29': False}, market.learned.add(PREV)       # recorded by mistake
    e.yahoo.quotes_show = DAY
    e.scan(NOW.replace(hour=17))
    assert not e.meta['closures'] and market.is_session(PREV)
    e.scan(NOW.replace(day=31, hour=8))
    assert np.allclose(e.hist.bars('TAA', DAY)[0]['close'], t[t.symbol == 'TAA'].close)


def test_old_or_missing_live_quotes():
    e = make(quote_time=E.stamp(DAY, market.OPEN) + 60)
    fails(e, NOW.replace(hour=15), 'minutes old')
    at = lambda h, m: E.stamp(DAY, datetime(2026, 1, 1, h, m).time())
    e = make(quote_time=at(10, 17))
    r = e.scan(NOW)
    assert r['asof'].startswith('2026-12-30T10:17') and 'Prices are 8 minutes old' in r['note']
    third = lambda q: {s: {**x, 'time': E.stamp(PREV, market.OPEN) if i % 3 else x['time']} for i, (s, x) in enumerate(q.items())}
    e = make()
    e.yahoo.edit = third
    fails(e, NOW, 'no price from today')
    e.yahoo.edit = lambda q: {s: x for i, (s, x) in enumerate(q.items()) if i % 2}
    fails(e, NOW, 'no price from today')
    e.yahoo.edit = lambda q: {s: ({**x, 'time': at(9, 50)} if s == 'TAA' else x) for s, x in q.items() if s != 'TAB'}
    r = e.scan(NOW)                                                                # one thin name, one missing: shown, counted
    assert r['asof'].startswith('2026-12-30T10:24') and '1 stocks have no price' in r['note'] and 'TAA' in r['note']
    assert next(x for x in r['rows'] if x['symbol'] == 'TAA')['price']


def test_failed_minute_request_keeps_rvol():
    good = {r['symbol']: r['rvol'] for r in make().scan(NOW)['rows']}
    e = make()
    e.yahoo.fail = {'1m'}
    r = e.scan(NOW)
    assert not e.meta['traded']['share'] and {x['symbol']: x['rvol'] for x in r['rows']} == good
    e.yahoo.fail = set()
    e.scan(NOW)
    share = dict(e.meta['traded']['share'])
    assert share and min(share.values()) > 0.9
    e.meta['traded']['at'] = dict.fromkeys(share, 0)
    e.yahoo.fail = {'1m'}
    e.scan(NOW)
    assert e.meta['traded']['share'] == share


def test_damaged_cache_files():
    t = walk()
    for name in ('daily.parquet', 'volume5m.parquet', 'pool.csv', 'meta.json', 'last_scan.json'):
        for how in ('gone', b'xx', b'[]'):
            e = make(t, cached=t)
            first = e.scan(NOW)
            e.close()
            f = e.dir / name
            f.unlink() if how == 'gone' else f.write_bytes(how)
            pool = pd.DataFrame(dict(symbol=(k := sorted(t.symbol.unique())) + [f'X{i}' for i in range(1000)])).assign(name=lambda d: d.symbol, yf=lambda d: d.symbol)
            src = FakeYahoo(t)
            real, src.quotes = src.quotes, lambda syms: real([s for s in syms if s in k])
            e = E.Engine(e.dir, src, pool=lambda: pool)
            e.restore()
            r = e.scan(NOW)
            assert r['live'] and [x['progress'] for x in r['rows']] == [x['progress'] for x in first['rows']], (name, how)
            e.close()


def test_past_dates_follow_the_history():
    t = walk()
    e = make(t, cached=t)
    e.scan(NOW)
    d = e.dates()[5]
    a = e.result(d)
    assert e.result(d) is a
    changed = t.copy()
    changed.loc[changed.date == pd.Timestamp(d), 'high'] *= 1.5
    e.hist = E.History(changed)
    assert e.result(d)['rows'] != a['rows']


def test_one_run_per_folder():
    e = make()
    try:
        E.Engine(e.dir, e.yahoo)
        raise AssertionError('two engines share a folder')
    except SystemExit as x:
        assert 'in use' in str(x)
    e.close()
    E.Engine(e.dir, e.yahoo).close()


def test_forgotten_day_is_not_a_closure():
    t = walk()
    old = t[t.date < pd.Timestamp(PREV)]
    for new in (lambda x: dict(prev_close=x['prev_close'] * 1.03), lambda x: dict(time=E.stamp(PREV, market.OPEN) + 23400)):
        e = make(old, cached=old)                                                 # Yahoo's bars skip a day its quotes know about
        e.yahoo.edit = lambda q: {s: {**x, **new(x)} for s, x in q.items()}
        fails(e, NOW, 'no complete daily bars')
        assert e.hist.last < PREV and not e.meta['closures']


def test_stalled_process_is_replaced():
    y = yahoo.Yahoo()
    try:
        r = y._batch([('X', 'quote', 0, 0)], 0.01)                             # far too short to even start
        assert r[0]['status'] == 'error' and y.proc is None
    finally:
        y.close()


# ---------- server ----------
def test_api():
    e = make()
    e.scan(NOW)
    gate, scans, real = threading.Event(), [], e.scan

    def slow():
        scans.append(1)
        gate.wait(10)
        return real(NOW)
    e.scan = slow
    http_, scanner = server.serve(e, 0, lambda: NOW)
    port = http_.server_address[1]
    threading.Thread(target=http_.serve_forever, daemon=True).start()
    scanner.start()

    def ask(path, method='GET', **headers):
        c = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
        c.request(method, path, headers={k.replace('_', '-'): v for k, v in headers.items()})
        r = c.getresponse()
        body = r.read()
        return r.status, json.loads(body) if r.getheader('Content-Type').startswith('application/json') else body
    try:
        assert http_.server_address[0] == '127.0.0.1'
        code, d = ask('/api/scan')
        assert code == 200 and d['live'] and not d['scanning'] and d['universe'] == len(d['rows']) and len(d['dates']) == 60
        sym = d['rows'][0]['symbol']
        assert ask('/api/scan?date=' + d['dates'][5])[1]['date'] == d['dates'][5]
        assert ask(f'/api/bars?symbol={sym}')[1]['ma_name'] == '9 EMA'
        for path, want in (('/api/scan?date=2026-13-99', 404), ('/api/scan?date=../../etc', 400), ('/api/scan?date=', 400), ('/api/scan?date=2020-01-02', 404),
                           ('/api/bars', 400), ('/api/bars?symbol=../../x', 400), ('/api/bars?symbol=ZZZZ', 404), ('/api/bars?symbol=%00', 400),
                           (f'/api/bars?symbol={sym}&date=x', 400), ('/../engine.py', 404), ('/engine.py', 404), ('/%2e%2e/README.md', 404),
                           ('/data/meta.json', 404)):
            code, body = ask(path)
            assert code == want and body['error'], (path, code)
        assert ask('/')[0] == 200 and b'<title>' in ask('/')[1] and ask('/app.js')[0] == 200
        assert ask('/api/scan', Host='evil.example')[0] == 403
        assert ask('/api/refresh', 'POST', Origin='http://evil.example')[0] == 403
        assert ask('/api/refresh', 'POST', Sec_Fetch_Site='cross-site')[0] == 403 and not scans
        assert ask('/api/refresh')[0] == 404
        for _ in range(3):
            assert ask('/api/refresh', 'POST', Origin=f'http://127.0.0.1:{port}') == (200, {'ok': True})
        assert ask('/api/scan')[1]['scanning'] and len(ask('/api/scan')[1]['rows']) == d['universe']      # old rows stay up during a scan
        gate.set()
        for _ in range(100):
            if not scanner.scanning:
                break
            time.sleep(0.1)
        time.sleep(0.3)
        assert len(scans) == 1 and not ask('/api/scan')[1]['scanning']
    finally:
        gate.set()
        http_.shutdown()
        http_.server_close()


def test_when_scans_repeat():
    e = make()
    e.scan(NOW)
    clock = [NOW]
    s = server.Scanner(e, lambda: clock[0])
    assert not s.due()                                            # nobody is looking
    s.asked = time.time()
    assert s.due()
    s.ended = time.time()
    assert not s.due()                                            # too soon
    s.ended = 0
    clock[0] = NOW.replace(hour=16, minute=5)
    assert s.due()                                                # one more scan after the close
    e.latest = {**e.latest, 'phase': 'settling'}
    assert not s.due()
    clock[0] = NOW.replace(hour=16, minute=30)
    s.asked = 0
    assert s.due()                                                # the evening scan needs no open page
    e.latest = {**e.latest, 'phase': 'done'}
    assert not s.due()


def test_new_listing_has_valid_json():
    d = walk()
    new = d.symbol.unique()[0]
    days = sorted(d.date.unique())
    d = d[(d.symbol != new) | (d.date >= days[-30])]                # 30 days old: no 50 EMA yet
    h = E.History(d)
    rows = E.build(h, h.dates[-1])
    json.dumps(rows, allow_nan=False)
    r = {x['symbol']: x for x in rows}
    assert r[new]['mid_slow'] is None and r[new]['year_high_pct'] is not None
    old = next(x for s, x in r.items() if s != new)
    c = h.P['close'][old['symbol']].iloc[:-1]
    assert abs(old['year_high_pct'] - 100 * c.iloc[-1] / c.iloc[-252:].max()) < 0.01      # days before the shown one only
    assert old['mid_slow'] is not None


if __name__ == '__main__':
    for k, f in list(globals().items()):
        if k.startswith('test_'):
            f()
            print('ok', k)
