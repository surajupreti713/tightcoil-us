"""Scan engine: daily history cache -> universe and gates as of the last completed day -> today's quotes -> rows for the page.

    python engine.py          one scan from the command line, prints timings

Files in data/ (all rebuilt from Yahoo if deleted): daily.parquet, volume5m.parquet, pool.csv, weeklys.json, meta.json, last_scan.json.
"""
import csv
import fcntl
import io
import json
import os
import re
import sys
import threading
import time
import urllib.request
from datetime import date, datetime, time as clock, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import formulas as F
import gates
import market
import setups
import yahoo

HERE = Path(__file__).resolve().parent
DAYS_SHOWN = 60
HISTORY_DAYS = 800                    # calendar days fetched for a new name
KEEP_SESSIONS = 520
OVERLAP_DAYS = 9                      # calendar days fetched again on each refresh, to notice splits and late corrections
PROFILE_DAYS = 36                     # calendar days of 5-minute bars: at least 20 sessions with room for holes
SLICE = 60                            # names whose volume profile and traded-minutes share are renewed per live scan
MAX_JOBS = 2000                       # daily-bar requests per scan at most; the next scan continues
FINAL_SLICE = 150                     # bars made from evening quotes that are replaced by Yahoo's daily bars, per scan
MEASURE = 300                         # names without a known traded-minutes share that are measured per scan
MAX_MISSING = 0.05                    # a scan fails if more of the stocks that matter are missing, whatever the reason
LAG_NOTE, LAG_FAIL = 5, 20            # minutes the typical quote may be behind before the page says so / the scan fails
GAP, GAP_SHOWN = 0.005, 0.05          # previous close vs stored close: checked above the first, not shown above the second if unexplained
PROFILE_LAG = 8                       # calendar days a profile may lag behind while it waits for its turn
REST_SLICE = 300                      # small names whose daily bars are filled in per scan; the ones that matter come first
MIN_PRICE = 10                        # the page shows only stocks above this, see app.js
PRICE = ['open', 'high', 'low', 'close']
SLOTS = [f'v{i}' for i in range(78)]
NOTE = 'Grade is our own formula. Body counts as 0% on a red candle.'


class ScanError(RuntimeError):
    pass


class Closed(Exception):
    """The market was shut on a day the calendar expected to be open."""


def stamp(d, t=clock(0)):
    return int(market.at(d, t).timestamp())


def frame(results):
    """Yahoo results -> long table symbol, ts (seconds), OHLCV. Rows without a price are dropped."""
    ok = [(s, r) for s, r in results.items() if r['status'] == 'ok']
    if not ok:
        return pd.DataFrame(columns=['symbol', 'ts', *PRICE, 'volume'])
    d = pd.DataFrame({'symbol': np.repeat([s for s, _ in ok], [len(r['ts']) for _, r in ok]),
                      **{k: np.concatenate([np.array(r[k], float) for _, r in ok]) for k in ('ts', *PRICE, 'volume')}})
    d['ts'] = d.ts.astype('int64')
    d['volume'] = d.volume.fillna(0.0)
    return d.dropna(subset=PRICE)


def add_day(d):
    """date (midnight, no zone) and minute after 09:30, in New York time."""
    t = pd.to_datetime(d.ts, unit='s', utc=True).dt.tz_convert(market.ET)
    return d.assign(date=t.dt.tz_localize(None).dt.normalize(), minute=t.dt.hour * 60 + t.dt.minute - 570)


def write(path, save):
    """Write next to the target, then swap, so a crash never leaves half a file."""
    tmp = path.with_name(path.name + '.tmp')
    save(tmp)
    os.replace(tmp, path)


# ---------- list of stocks ----------
BAD_NAME = re.compile(r'(?:%|\bwarrants?\b|\brights?\b|\bpreferred\b|\bpreference\b|\bnotes? due\b|\bnotes\b|\bdebentures?\b|\bunits?\b(?!ed)|'
                      r'\bsubordinated\b|each representing (?:a )?1/|\bfund\b|\bmunicipal\b|\bETNs?\b|\bETF\b)', re.I)


EXCHANGE = dict(Q='Nasdaq', N='NYSE', A='NYSE American')


def parse_pool(nasdaq, other):
    """US common stocks and ADRs from the two public exchange files."""
    a, b = (pd.read_csv(io.StringIO(x), sep='|', keep_default_na=False)[:-1] for x in (nasdaq, other))
    a = a.assign(symbol=a['Symbol'], exch='Q')
    b = b.assign(symbol=b['ACT Symbol'], exch=b['Exchange'])
    x = pd.concat([a, b])[['symbol', 'Security Name', 'exch', 'ETF', 'Test Issue']]
    x.columns = ['symbol', 'name', 'exch', 'etf', 'test']
    ok = (x.etf != 'Y') & (x.test == 'N') & x.symbol.str.fullmatch(r'[A-Z]{1,5}(\.[ABC])?') & x.exch.isin(list('QNA'))
    ok &= ~((x.exch == 'Q') & x.symbol.str.fullmatch(r'[A-Z]{4}[WURPZ]'))
    ok &= ~x.name.str.replace(r'common units?', 'common', case=False, regex=True).str.contains(BAD_NAME)
    x = x[ok].drop_duplicates('symbol')
    return x.assign(yf=x.symbol.str.replace('.', '-', regex=False), exch=x.exch.map(EXCHANGE))[['symbol', 'name', 'yf', 'exch']]


def parse_weeklys(text):
    """Stocks in the equity section of Cboe's list of weekly options, without dots (BRKB)."""
    rows = list(csv.reader(io.StringIO(text)))
    first = next(i for i, r in enumerate(rows) if r and r[0].strip().lower().endswith('weeklys - equity'))
    got = sorted({r[0].strip() for r in rows[first + 1:] if len(r) > 1 and re.fullmatch('[A-Z]{1,6}', r[0].strip())})
    if len(got) < 300:
        raise ValueError('list too short')
    return got


def download_weeklys():
    q = urllib.request.Request('https://www.cboe.com/available_weeklys/get_csv_download/', headers={'User-Agent': 'Mozilla/5.0'})
    return parse_weeklys(urllib.request.urlopen(q, timeout=30).read().decode('latin-1'))


def download_pool():
    def text(f):
        q = urllib.request.Request('https://www.nasdaqtrader.com/dynamic/SymDir/' + f, headers={'User-Agent': 'Mozilla/5.0'})
        return urllib.request.urlopen(q, timeout=30).read().decode()
    return parse_pool(text('nasdaqlisted.txt'), text('otherlisted.txt'))


def short_name(s):
    s = re.split(r'\s+-\s+', str(s))[0]
    return re.sub(r'\s*(?:Class [A-C]\s+)?(?:Common (?:Stock|Shares?)|Ordinary Shares?|American Depositary Shares?).*$', '', s, flags=re.I).strip(' ,')


# ---------- history in memory ----------
class History:
    """Completed daily bars as date x symbol tables, plus gates for the last sessions. Replaced as a whole, never edited while shared."""

    def __init__(self, long):
        di, days = pd.factorize(long['date'], sort=True)
        si, syms = pd.factorize(long['symbol'], sort=True)
        P = {}
        for k in (*PRICE, 'volume'):
            a = np.full((len(days), len(syms)), np.nan)
            a[di, si] = long[k].to_numpy(float)
            P[k] = pd.DataFrame(a, index=pd.DatetimeIndex(days, name='date'), columns=pd.Index(syms, name='symbol'))
        n = P['close'].notna().sum(axis=1)
        real = n > 0.1 * n.max()                        # a day with prices for a handful of names is not a session
        self.P = {k: x[real] for k, x in P.items()}
        self.dates = [t.date() for t in self.P['close'].index]
        self.pos = {s: i for i, s in enumerate(self.P['close'].columns)}
        self.A = {k: x.to_numpy() for k, x in self.P.items()}
        self.G = self._gates(self.P)
        self.names_cache = {}

    @staticmethod
    def _gates(P):
        """Gates for the last sessions, a few hundred names at a time to keep memory low."""
        n, parts = P['close'].shape[1], []
        for i in range(0, n, 500):
            g = gates.compute({k: x.iloc[:, i:i + 500] for k, x in P.items()})
            parts.append({k: x.iloc[-DAYS_SHOWN - 2:].copy() for k, x in g.items()})
        return {k: pd.concat([p[k] for p in parts], axis=1) for k in parts[0]}

    @property
    def last(self):
        return self.dates[-1]

    def last_bars(self):
        """{symbol: ISO date of its newest bar}."""
        has = ~np.isnan(self.A['close'])
        i = len(self.dates) - 1 - has[::-1].argmax(axis=0)
        days = [d.isoformat() for d in self.dates]
        return {s: days[i[j]] for s, j in self.pos.items() if has[i[j], j]}

    def before(self, d):
        """Last session before day d."""
        i = np.searchsorted(self.dates, d) - 1
        if i < 0:
            raise ScanError(f'no history before {d}')
        return self.dates[i]

    def bars(self, sym, through, n=None):
        """Completed bars up to and including `through`, oldest first."""
        i, end = self.pos[sym], int(np.searchsorted(self.dates, through, side='right'))
        ok = np.flatnonzero(~np.isnan(self.A['close'][:end, i]))
        ok = ok[-n:] if n else ok
        return {k: a[ok, i] for k, a in self.A.items()}, ok

    def scaled(self, factors):
        """A copy in which some names' whole history is multiplied by a split factor (price x f, volume / f)."""
        new = object.__new__(History)
        new.__dict__.update(self.__dict__)
        new.P = {k: x.copy() for k, x in self.P.items()}
        for s, f in factors.items():
            for k in PRICE:
                new.P[k][s] *= f
            new.P['volume'][s] /= f
        part = self._gates({k: x[list(factors)] for k, x in new.P.items()})
        new.G = {k: x.copy() for k, x in self.G.items()}
        for k, x in part.items():
            new.G[k][list(factors)] = x
        new.A = {k: x.to_numpy() for k, x in new.P.items()}
        new.names_cache = {}
        return new

    def setup_name(self, sym, asof):
        key = sym, asof
        if key not in self.names_cache:
            b, ok = self.bars(sym, self.last)
            got = setups.names(*(b[k] for k in (*PRICE, 'volume')), last=DAYS_SHOWN + 2)
            for i, name in zip(ok[-len(got):], got):
                self.names_cache[sym, self.dates[i]] = name
        return self.names_cache.get(key, '')


# ---------- one scan, no network ----------
def bars_from_minutes(minutes, elapsed):
    """1-minute rows of one name, cut to the first `elapsed` minutes -> (today's bar with volume, share of minutes traded), or None."""
    k = minutes['minute'] < elapsed
    if not k.any():
        return None
    vol = np.zeros(int(np.ceil(elapsed)))
    np.add.at(vol, minutes['minute'][k], minutes['volume'][k])
    bar = dict(open=float(minutes['open'][k][0]), high=float(minutes['high'][k].max()), low=float(minutes['low'][k].min()),
               price=float(minutes['close'][k][-1]), volume=float(F.drop_blocks(vol).sum()))
    return bar, float((vol > 0).sum() / elapsed)


def split_minutes(df):
    """Long 1-minute table -> {symbol: arrays}, in time order."""
    df = df.sort_values(['symbol', 'ts'])
    cols = {k: df[k].to_numpy() for k in ('minute', *PRICE, 'volume')}
    syms, start = np.unique(df.symbol.to_numpy(dtype=str), return_index=True)
    ends = [*start[1:], len(df)]
    return {str(s): {k: v[a:b] for k, v in cols.items()} for s, a, b in zip(syms, start, ends)}


def known(v):
    """A rounded number, or None when there is none yet (a new listing has no 50 EMA)."""
    return round(float(v), 3) if np.isfinite(v) else None


def build(hist, day, names=None, live=None, elapsed=None, traded=None, profiles=None, curve=F.CURVE, red_body_zero=True):
    """All rows for `day`. Universe, gates, setup name, yesterday's bar and every average use completed days BEFORE `day` only.
    live (quotes or replay): {symbol: dict(open, high, low, price, volume)}, elapsed = minutes since the open, None once the day is over.
    live None: the finished daily bar of `day`."""
    prev = hist.before(day)
    if pd.Timestamp(prev) not in hist.G['universe'].index:
        raise ScanError(f'{day} is too far back')
    snap, names, profiles, traded, rows = gates.snapshot(hist.G, prev), names or {}, profiles or {}, traded or {}, []
    di = None if live is not None else hist.dates.index(day)
    for r in snap.itertuples():
        s = r.Index
        h, _ = hist.bars(s, prev, 130)
        yr = hist.bars(s, prev, 252)[0]['close']
        row = dict.fromkeys(('grade', 'progress', 'rvol', 'close_pct', 'lod_pct', 'waiting', 'above_pct', 'body_pct', 'range_pct', 'chg_pct',
                             'price', 'open', 'high', 'low', 'volume'))
        if live is not None:
            bar = live.get(s)
        else:
            bar = dict(zip(('open', 'high', 'low', 'price', 'volume'), (float(hist.A[k][di, hist.pos[s]]) for k in (*PRICE, 'volume'))))
            bar = bar if bar['price'] == bar['price'] else None
        if bar:
            if elapsed is None:
                rv = F.rvol_day(bar['volume'], h['volume'])
            else:
                rv = F.rvol_live(bar['volume'], traded.get(s), elapsed, h['volume'], profiles.get(s), curve)
            row.update(F.columns(bar, h, rv, red_body_zero), **bar)
        row = {k: round(v, 4) if isinstance(v, float) else v for k, v in row.items()}
        setup = bool(r.setup)
        rows.append(dict(symbol=s.replace('-', '.'), name=names.get(s, ''), setup=setup, setup_name=hist.setup_name(s, prev) if setup else '',
                         gates={g: bool(getattr(r, g)) for g in gates.GATES}, gate_notes={g: getattr(r, 'note_' + g) for g in gates.GATES},
                         **row, prev_high=round(float(h['high'][-1]), 4),
                         # parts of the page's Strength rank, all known before `day` opens
                         year_high_pct=known(100 * yr[-1] / np.nanmax(yr)), fast_mid=known(r.fast_mid), mid_slow=known(r.mid_slow)))
    rows.sort(key=lambda r: (r['progress'] is None, -(r['progress'] or 0), -(r['rvol'] or 0), r['symbol']))
    return rows


# ---------- engine: cache + network ----------
class Engine:
    """One engine per data folder at a time: the folder is locked until close() or the end of the process."""

    def __init__(self, data=HERE / 'data', source=None, pool=download_pool):
        self.dir = Path(data)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.guard = open(self.dir / '.lock', 'w')
        try:
            fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.guard.close()
            raise SystemExit(f'{self.dir} is in use by another run (the server?). Stop it first.')
        self.yahoo = source or yahoo.Yahoo()
        self.fetch_pool = pool
        self.lock = threading.Lock()                    # guards `past`
        self.past = {}
        self.loaded = threading.Event()
        self.hist = self.latest = self.vol5 = self.live_hist = None
        self.names, self.log, self.missing = {}, {}, 0
        self.exchange, self.weeklys = {}, set()
        self.verdicts, self.fetched = {}, {}             # today's split checks; dates seen in the last daily download
        try:
            self.meta = json.loads((self.dir / 'meta.json').read_text())
        except (OSError, ValueError):
            self.meta = {}
        if not isinstance(self.meta, dict):
            self.meta = {}
        for k in ('tries', 'vol5', 'names', 'provisional', 'closures'):
            if not isinstance(self.meta.get(k), dict):
                self.meta[k] = {}
        self.meta.pop('daily', None)                    # older layout; the history itself says how far it goes
        market.learned.clear()
        market.learned.update(date.fromisoformat(d) for d in self.meta['closures'])

    def read_cache(self, name, columns):
        """A cache table, or None if it is missing or damaged. A damaged file is put aside and rebuilt."""
        f = self.dir / name
        if not f.exists():
            return None
        try:
            d = pd.read_parquet(f, columns=columns)
            d['date'] = pd.to_datetime(d['date'])
            if len(d):
                return d
        except Exception as e:
            print(f'{name} is damaged ({type(e).__name__}) and will be rebuilt', file=sys.stderr)
        os.replace(f, f.with_name(name + '.bad'))
        return None

    def timed(self, name, t):
        self.log[name] = round(time.time() - t, 1)

    def save_meta(self):
        write(self.dir / 'meta.json', lambda p: p.write_text(json.dumps(self.meta)))

    def pool(self):
        """Symbols in Yahoo spelling. The list is renewed weekly; an old one is better than none."""
        f, p = self.dir / 'pool.csv', None
        try:
            p = pd.read_csv(f, keep_default_na=False)
            p = p[['symbol', 'name', 'yf', *(['exch'] if 'exch' in p else [])]]
        except Exception:                               # missing or damaged
            pass
        if p is None or not len(p) or 'exch' not in p or time.time() - f.stat().st_mtime > 7 * 86400:
            try:
                new = self.fetch_pool()
                if len(new) < 1000:
                    raise ValueError('list too short')
                write(f, lambda t: new.to_csv(t, index=False))
                p = new
            except Exception as e:
                if p is None or not len(p):
                    raise ScanError(f'could not get the list of stocks ({type(e).__name__})')
                os.utime(f)
        self.exchange = dict(zip(p.symbol, p.exch)) if 'exch' in p else {}
        self.names = {**{y: short_name(n) for y, n in zip(p.yf, p['name'])}, **self.meta['names']}
        return list(p.yf)

    def load_weeklys(self):
        """Stocks with weekly options, renewed daily from Cboe. If that fails the last list is kept, at worst the one in weeklys.txt."""
        f, old = self.dir / 'weeklys.json', {}
        try:
            old = json.loads(f.read_text())
            self.weeklys = set(old['symbols'])
        except (OSError, ValueError, KeyError, TypeError):
            old = {}
        if time.time() - old.get('at', 0) > 20 * 3600:
            try:
                got = download_weeklys()
                self.weeklys = set(got)
                write(f, lambda p: p.write_text(json.dumps(dict(at=time.time(), symbols=got))))
            except Exception as e:
                print(f'weekly options list not renewed ({type(e).__name__})', file=sys.stderr)
        if not self.weeklys:
            self.weeklys = set((HERE / 'weeklys.txt').read_text().split())

    def eligible(self, sym):
        """NYSE or Nasdaq, with weekly options. A stock whose exchange is not known counts as listed there. The page applies the same rule."""
        return sym.replace('.', '') in self.weeklys and self.exchange.get(sym, '') in ('', 'NYSE', 'Nasdaq')

    # daily history
    def load_history(self):
        if self.hist is None:
            t = time.time()
            d = self.read_cache('daily.parquet', ['date', 'symbol', *PRICE, 'volume'])
            if d is None:
                self.meta['provisional'], self.meta['tries'] = {}, {}
            else:
                self.hist = History(d)
            self.timed('load', t)
        self.loaded.set()

    def near_universe(self, syms, quotes=None):
        """Names that could be in the universe: close to its limits in the stored history, or, for new names, by their quote."""
        near, known, quotes = set(), self.hist.pos if self.hist else {}, quotes or {}
        if self.hist:
            a, v, p = (self.hist.G[k].ffill().iloc[-1] for k in ('atr_pct', 'avg_volume', 'price'))
            near = set(p.index[(a > 0.75 * gates.PARAMS['atr_pct_min']) & (v > 500e3) & (p > 2.5)])
        big = lambda q: q and (q['price'] or 0) > 2.5 and max(q['avg10'] or 0, q['avg90'] or 0) > 500e3
        return {s for s in syms if s in near or s not in known and big(quotes.get(s))}

    def probe(self, target, now, near, quotes):
        """Ask for the daily bars of 30 busy names around `target` -> 'open', 'late' (Yahoo is not ready) or 'closed' (no such session)."""
        size = lambda s: (quotes.get(s) or {}).get('avg90') or (float(np.nan_to_num(self.hist.G['avg_volume'][s].iloc[-1])) if self.hist and s in self.hist.pos else 0)
        names = sorted(near, key=lambda s: (-size(s), s))[:30]
        end = stamp(max(now.astimezone(market.ET).date(), target) + timedelta(1))
        try:
            got = self.yahoo.get([(s, '1d', stamp(target - timedelta(OVERLAP_DAYS)), end) for s in names])
        except yahoo.RateLimited as e:
            raise ScanError(str(e))
        ok = [r for r in got.values() if r['status'] == 'ok']
        if len(ok) < 0.7 * len(names) or not ok:
            return 'late'
        day = lambda t: datetime.fromtimestamp(t, market.ET).date()
        # a row without a price means Yahoo knows the session but has no bar yet; a shut market has no row at all
        rows = [{day(t): c is not None for t, c in zip(r['ts'], r['close'])} for r in ok]
        if sum(bool(r.get(target)) for r in rows) >= 0.5 * len(rows):
            return 'open'
        nobody = sum(target in r for r in rows) <= 0.05 * len(rows)
        # quotes must agree: none from that day, and a later day's previous close is still the last close we have
        seen = [quotes[s] for s in names if (quotes.get(s) or {}).get('time')]
        if sum(day(q['time']) == target for q in seen) > 0.05 * len(seen):
            return 'late'
        later = [abs(quotes[s]['prev_close'] / self.hist.bars(s, target, 1)[0]['close'][-1] - 1) <= GAP for s in names
                 if self.hist and s in self.hist.pos and s in quotes and quotes[s]['prev_close'] and day(quotes[s]['time'] or 0) > target]
        if sum(later) < 0.8 * len(later):
            return 'late'
        return 'closed' if nobody and sum(any(d < target for d in r) for r in rows) >= 0.9 * len(rows) else 'late'

    def close_day(self, target):
        self.meta['closures'][target.isoformat()] = False   # False = to be confirmed once a later session exists
        market.learned.add(target)
        self.save_meta()
        raise Closed(target)

    def confirm_closures(self, now):
        """A closure was read from missing data, so it is checked once more after the next session, and undone if bars have turned up."""
        for d, sure in list(self.meta['closures'].items()):
            c = date.fromisoformat(d)
            if sure or self.hist is None or self.hist.last <= c:
                continue
            got = self.probe(c, now, self.near_universe(list(self.hist.pos)), {})
            if got == 'closed':
                self.meta['closures'][d] = True
            elif got == 'open':
                del self.meta['closures'][d]
                market.learned.discard(c)
                self.meta['provisional'] = {s: min(d, self.meta['provisional'].get(s, d)) for s in self.hist.pos}   # fetch that day for all
            self.save_meta()

    def check_session(self, target, now, evening, near, quotes):
        """Before a new day is stored: is it a real, finished session? Raises ScanError if Yahoo is not ready, Closed if there was none."""
        if evening:
            times = [quotes[s]['time'] for s in near if (quotes.get(s) or {}).get('time')]
            if len(times) < 0.9 * len(near) or not times:
                raise ScanError('Yahoo sent no closing quotes for many stocks')
            mid = float(np.median(times))
            if mid >= stamp(target, market.close_time(target)):
                return
            if mid >= stamp(target, market.OPEN):
                raise ScanError(f"Yahoo's quotes stop at {datetime.fromtimestamp(mid, market.ET):%H:%M}, before the close")
        got = self.probe(target, now, near, quotes)
        if got == 'closed':
            self.close_day(target)
        if got == 'late':
            raise ScanError(f'Yahoo has no complete daily bars for {target} yet')

    def refresh_daily(self, target, now):
        """Bring the daily history up to the completed session `target`.
        Evening of `target`: quotes (200 per request) give the bars of all names whose quote is from the close. These are provisional and are
        replaced by Yahoo's own daily bars from the next day on, a slice per scan.
        Everything else is fetched name by name: names near the universe first, the others a slice per scan, because Yahoo blocks a few
        thousand requests in a row. A name whose old prices changed scale (split, stock dividend) is fetched again in full."""
        t0, want, today = time.time(), target.isoformat(), now.astimezone(market.ET).date()
        syms, hist, prov = self.pool(), self.hist, self.meta['provisional']
        last = hist.last_bars() if hist else {}
        key = f'{want} {int(now.timestamp() // 3600)}'  # at most 3 tries per name and hour
        if self.meta.get('tries_for') != key:
            self.meta['tries'], self.meta['tries_for'] = {}, key
        tries = self.meta['tries']
        todo = [s for s in syms if last.get(s, '') < want and tries.get(s, 0) < 3]
        near_old, evening, quotes, ready = self.near_universe(syms), today == target, {}, {}
        redo = sorted((s for s, d in prov.items() if d < today.isoformat() and s in last and last[s] >= want), key=lambda s: (s not in near_old, s))[:FINAL_SLICE]
        near = near_old
        if todo:
            try:
                quotes, failed = self.yahoo.quotes(todo)
            except yahoo.RateLimited as e:
                raise ScanError(str(e))
            if failed > MAX_MISSING * len(todo):
                raise ScanError(f'Yahoo sent no quotes for {failed} stocks')
            near = self.near_universe(syms, quotes)
            if hist is None or hist.last < target:
                self.check_session(target, now, evening, [s for s in todo if s in near], quotes)
        final, before = stamp(target, market.close_time(target)) - 60, market.previous(target).isoformat()
        for s in todo if evening else ():
            q = quotes.get(s)
            if q and last.get(s) == before and (q['time'] or 0) >= final and all(q[k] for k in ('open', 'high', 'low', 'price', 'prev_close', 'volume')) \
                    and abs(q['prev_close'] / hist.bars(s, target, 1)[0]['close'][-1] - 1) <= GAP:
                ready[s] = dict(date=pd.Timestamp(target), symbol=s, open=q['open'], high=max(q['high'], q['price']), low=min(q['low'], q['price']),
                                close=q['price'], volume=float(q['volume']))
        ask = [s for s in todo if s not in ready]
        ask = ([s for s in ask if s in near] + [s for s in ask if s not in near][:REST_SLICE])[:MAX_JOBS]
        end = stamp(target + timedelta(1))
        full = lambda s: (s, '1d', stamp(target - timedelta(HISTORY_DAYS)), end)
        since = lambda s: date.fromisoformat(min(last[s], prov.get(s, last[s])))
        jobs = [(s, '1d', stamp(since(s) - timedelta(OVERLAP_DAYS)), end) if s in last and since(s) > target - timedelta(60) else full(s) for s in ask + redo]
        got, limited, moved = {}, None, []
        if jobs:
            try:
                self.yahoo.get(jobs, on_batch=got.update, pause=1.0 if len(jobs) > 1000 else 0.25)
            except yahoo.RateLimited as e:
                limited = e
        if got or ready:
            moved, limited = self.store(got, ready, {j[0] for j in jobs if j == full(j[0])}, full, target, limited)
        last = self.hist.last_bars() if self.hist else {}
        for s in ready:
            prov.setdefault(s, want)
        for s in redo:
            if s in got and s not in moved and prov[s] in self.fetched.get(s, ()):
                del prov[s]
        for s in ask:
            if s in got and last.get(s, '') < want:
                tries[s] = tries.get(s, 0) + 1
        self.missing = sum(last.get(s, '') < want for s in near)
        self.save_meta()
        self.log.update(daily_names=len(todo), daily_from_quotes=len(ready), daily_requests=len(jobs), finalized=len(redo), split_refetch=len(moved))
        self.timed('daily', t0)
        if self.missing > MAX_MISSING * len(near) or not self.hist:
            raise ScanError(f'{limited or "Yahoo did not send all daily bars"}, {self.missing} stocks still to load; the next scan continues')

    def store(self, got, ready, whole, full, target, limited=None):
        """Merge fetched daily bars and quote-made bars into the history file. -> (names whose price scale changed, rate limit or None)."""
        f, cols = self.dir / 'daily.parquet', ['date', 'symbol', *PRICE, 'volume']
        clean = lambda res: (lambda d: d[d.date <= pd.Timestamp(target)][cols])(add_day(frame(res)))
        old = self.read_cache('daily.parquet', cols) if self.hist else None
        if old is None:
            old = pd.DataFrame(columns=cols).astype({'date': 'datetime64[ns]', **dict.fromkeys((*PRICE, 'volume'), float)})
        new = clean(got)
        self.fetched = {s: set(x.strftime('%Y-%m-%d')) for s, x in new.groupby('symbol').date.agg(pd.DatetimeIndex).items()} if len(new) else {}
        both = new.merge(old, on=['date', 'symbol'], suffixes=('', '_old'))
        ratio = (both.close / both.close_old).groupby(both.symbol).median()
        moved = [s for s in ratio.index[(ratio - 1).abs() > GAP] if s not in whole]
        if moved:
            again = {}
            try:
                if not limited:
                    self.yahoo.get([full(s) for s in moved], on_batch=again.update)
            except yahoo.RateLimited as e:
                limited = e
            again = clean(again)
            new = pd.concat([x for x in (new[~new.symbol.isin(moved)], again) if len(x)] or [again])
            whole = whole | set(again.symbol)
        self.drop_profiles([s for s in moved if s in whole], market.previous(target))
        # rows that say nothing new are not worth rewriting the file for
        same = np.ones(len(both), bool)
        for k in (*PRICE, 'volume'):
            same &= np.isclose(both[k], both[k + '_old'], rtol=1e-3 if k == 'volume' else 1e-4, atol=0)
        known = pd.MultiIndex.from_frame(both.loc[same, ['symbol', 'date']])
        new = new[new.symbol.isin(whole) | ~pd.MultiIndex.from_frame(new[['symbol', 'date']]).isin(known)]
        new = pd.concat([x for x in (new, pd.DataFrame(list(ready.values()))) if len(x)] or [new])
        if len(new):
            keep = old[~old.symbol.isin(whole & set(new.symbol))]
            d = pd.concat([keep, new[cols]]) if len(keep) else new[cols]
            d = d.drop_duplicates(['symbol', 'date'], keep='last').sort_values(['symbol', 'date'])
            d = d[d.date >= np.sort(d.date.unique())[-KEEP_SESSIONS:][0]]
            write(f, lambda p: d.to_parquet(p, index=False))
            self.hist = History(d)
        return moved, limited

    # 5-minute volume profiles
    def load_profiles(self):
        if self.vol5 is None:
            self.vol5 = self.read_cache('volume5m.parquet', ['symbol', 'date', *SLOTS])
            if self.vol5 is None:
                self.vol5, self.meta['vol5'] = pd.DataFrame(columns=['symbol', 'date', *SLOTS]), {}
            for s, d in self.vol5.groupby('symbol').date.max().items():
                self.meta['vol5'].setdefault(s, d.date().isoformat())

    def drop_profiles(self, syms, through):
        """After a split the old volumes are on another scale: start again from the split. Until 20 days exist the market curve is used."""
        if syms:
            self.load_profiles()
            self.vol5 = self.vol5[~self.vol5.symbol.isin(syms)]
            for s in syms:
                self.meta['vol5'][s] = through.isoformat()
            write(self.dir / 'volume5m.parquet', lambda p: self.vol5.to_parquet(p, index=False))

    def refresh_profiles(self, syms, target):
        self.load_profiles()
        t0, through, first = time.time(), self.meta['vol5'], target - timedelta(PROFILE_DAYS)
        usable = (target - timedelta(PROFILE_LAG)).isoformat()
        behind = sorted((s for s in syms if through.get(s, '') < target.isoformat()), key=lambda s: through.get(s, ''))
        urgent = [s for s in behind if through.get(s, '') < usable]
        todo = urgent + [s for s in behind if through.get(s, '') >= usable][:max(0, SLICE - len(urgent))]
        if not todo:
            return
        start = lambda s: max(first, date.fromisoformat(through[s]) + timedelta(1)) if s in through else first
        got = {}
        try:
            self.yahoo.get([(s, '5m', stamp(start(s)), stamp(target + timedelta(1))) for s in todo], on_batch=got.update)
        except yahoo.RateLimited:                       # names without a profile use the market-wide curve until the next scan
            pass
        d = add_day(frame(got))
        d = d[(d.minute >= 0) & (d.minute < 390) & (d.date <= pd.Timestamp(target))]
        if len(d):
            w = d.assign(slot=d.minute // 5).pivot_table(index=['symbol', 'date'], columns='slot', values='volume', aggfunc='sum')
            w = w.reindex(columns=range(78)).astype('float32')
            w.columns = SLOTS
            w = w.reset_index()
            x = pd.concat([self.vol5, w]) if len(self.vol5) else w
            x = x.drop_duplicates(['symbol', 'date'], keep='last').sort_values(['symbol', 'date'])
            self.vol5 = x[x.date >= pd.Timestamp(target - timedelta(60))]
            write(self.dir / 'volume5m.parquet', lambda p: self.vol5.to_parquet(p, index=False))
        for s in todo:
            if got.get(s, {}).get('status') in ('ok', 'empty'):
                through[s] = target.isoformat()
        self.save_meta()
        self.log['profile_names'] = len(todo)
        self.timed('profiles', t0)

    def profiles(self, hist, syms, target):
        """{symbol: day x slot volumes} from completed days up to target, with Yahoo's running-total errors removed."""
        self.load_profiles()
        d = self.vol5[self.vol5.symbol.isin(syms) & (self.vol5.date <= pd.Timestamp(target))]
        v, sy = d[SLOTS].to_numpy(float), d.symbol.to_numpy(dtype=str)
        day = {pd.Timestamp(x): i for i, x in enumerate(hist.dates)}
        total = [hist.A['volume'][day[t], hist.pos[s]] if t in day and s in hist.pos else np.nan for t, s in zip(d.date, sy)]
        v = F.repair_slots(v, total)
        u, i = np.unique(sy, return_index=True)
        return {str(s): v[a:b] for s, a, b in zip(u, i, [*i[1:], len(d)])}

    # today
    def fetch_minutes(self, syms, day):
        """1-minute bars of one session -> ({symbol: arrays}, set of symbols Yahoo answered for)."""
        got = {}
        try:
            self.yahoo.get([(s, '1m', stamp(day), stamp(day + timedelta(1))) for s in syms], on_batch=got.update)
        except yahoo.RateLimited:                       # what arrived is still good
            pass
        d = add_day(frame(got))
        return (split_minutes(d[(d.date == pd.Timestamp(day)) & (d.minute >= 0) & (d.ts < stamp(day, market.close_time(day)))]),
                {s for s, r in got.items() if r['status'] == 'ok'})

    def traded_shares(self, syms, day, elapsed):
        """Share of the day's minutes with a trade. Needs one request per name and changes slowly, so the last known value is used and
        renewed a slice per scan. Nothing is measured in the first minutes, when the share says little. A failed request changes nothing."""
        t, now = self.meta.get('traded'), time.time()
        if not isinstance(t, dict) or not isinstance(t.get('share'), dict) or not isinstance(t.get('at'), dict):
            t = self.meta['traded'] = dict(share={}, at={})
        if elapsed < 15:
            return t['share']
        new = [s for s in syms if s not in t['at']][:MEASURE]
        old = sorted((s for s in syms if s in t['at'] and now - t['at'][s] > 600), key=lambda s: t['at'][s])
        ask = new + old[:max(0, SLICE - len(new))]
        got, answered = self.fetch_minutes(ask, day) if ask else ({}, set())
        for s in answered:
            b = bars_from_minutes(got[s], elapsed) if s in got else None
            t['share'][s], t['at'][s] = round(b[1], 3) if b else 0.0, now
        self.log['share_names'] = len(ask)
        return t['share']

    def match_scale(self, hist, day, prev, live, profiles):
        """Yahoo's previous close should equal the stored one. If not, the stock split, paid a stock dividend or went ex-dividend today.
        The history is fetched again. If Yahoo has rescaled it, it replaces the stored one; if Yahoo reports a split for today, that exact
        ratio is applied. No ratio is ever guessed. -> (history, names not to show, names shown but flagged)."""
        ratio = {s: q['prev_close'] / hist.bars(s, prev, 1)[0]['close'][-1] for s, q in live.items() if q['prev_close']}
        off = {s for s, r in ratio.items() if abs(r - 1) > GAP}
        ask = [s for s in off if s not in self.verdicts or self.verdicts[s][0] != day or time.time() - self.verdicts[s][1] > 1800][:100]
        if ask:
            got, end = {}, stamp(day + timedelta(1))
            full = lambda s: (s, '1d', stamp(prev - timedelta(HISTORY_DAYS)), end)
            try:
                self.yahoo.get([full(s) for s in ask], on_batch=got.update)
            except yahoo.RateLimited:
                pass
            got = {s: r for s, r in got.items() if r['status'] == 'ok'}
            fresh = add_day(frame(got))
            fresh = fresh[fresh.date == pd.Timestamp(prev)].set_index('symbol').close.to_dict()
            rescaled = {s for s in fresh if abs(fresh[s] / hist.bars(s, prev, 1)[0]['close'][-1] - 1) > GAP}
            if rescaled:
                self.store({s: got[s] for s in rescaled}, {}, rescaled, full, prev)
                self.drop_profiles(rescaled, prev)
                for s in rescaled:
                    profiles.pop(s, None)
                hist = self.hist
            for s in fresh:
                today = [f for t, f in got[s].get('splits', ()) if datetime.fromtimestamp(t, market.ET).date() == day]
                stored = hist.bars(s, prev, 1)[0]['close'][-1]
                f = float(np.prod(today)) if today else 1.0
                fits = abs(live[s]['prev_close'] / (stored * f) - 1) <= GAP_SHOWN and abs(live[s]['prev_close'] / stored - 1) > GAP
                self.verdicts[s] = day, time.time(), f if fits else 1.0
        factors = {s: self.verdicts[s][2] for s in off if s in self.verdicts and self.verdicts[s][0] == day and self.verdicts[s][2] != 1}
        if factors:
            hist = hist.scaled(factors)
        for s in factors:
            profiles.pop(s, None)
        rest = {s: abs(live[s]['prev_close'] / hist.bars(s, prev, 1)[0]['close'][-1] - 1) for s in off}
        checked = lambda s: s in self.verdicts and self.verdicts[s][0] == day
        hide = sorted(s for s, r in rest.items() if r > GAP_SHOWN or r > GAP and not checked(s))
        return hist, hide, sorted(s for s, r in rest.items() if r > GAP and s not in hide)

    def note(self, *parts):
        return ' '.join([NOTE, *(p for p in parts if p)])

    def finish(self, day, phase, asof, rows, note):
        for r in rows:                                  # today's lists, also for past dates
            r['exchange'], r['weekly'] = self.exchange.get(r['symbol'], ''), r['symbol'].replace('.', '') in self.weeklys
        return dict(asof=asof.isoformat(timespec='seconds'), date=day.isoformat(), live=phase == 'open', phase=phase, source='Yahoo',
                    universe=len(rows), setups=sum(r['setup'] for r in rows), note=note, rows=rows)

    def scan(self, now=None):
        """The scan for the session that `now` belongs to. Stores and returns the result; raises ScanError and keeps the old one if it cannot."""
        fixed, now = now, now or datetime.now(market.ET)
        t0, self.log = time.time(), {}
        self.load_history()
        self.load_weeklys()
        self.pool()
        for _ in range(5):                              # again if the expected session turns out to be a closure
            day, phase = market.phase(now)
            target = day if phase == 'done' else market.previous(day)
            if self.latest is None and self.hist is not None and self.hist.last >= target:
                self.latest = self.view(target)         # something to look at while the scan runs
            try:
                self.refresh_daily(target, now)
                break
            except Closed:
                continue
        self.confirm_closures(now)
        hist = self.hist
        if hist is None or hist.last < target:
            raise ScanError(f'Yahoo has no complete daily bars for {target} yet')
        note = f'{self.missing} stocks have no bar for {target} and are left out.' if self.missing else ''
        res = None
        if phase != 'done':
            res = self.scan_session(hist, day, target, phase, fixed, note)
            if res is None:
                phase, note = 'done', f'No trades reported for {day}.'
        if res is None:
            res = self.view(target, note)
        self.timed('total', t0)
        with self.lock:
            self.latest = res
        write(self.dir / 'last_scan.json', lambda p: p.write_text(json.dumps(res)))
        return res

    def scan_session(self, hist, day, prev, phase, fixed, note):
        g = hist.G['universe'].loc[pd.Timestamp(prev)]
        uni = list(g.index[g.astype(bool)])
        opened, now = stamp(day, market.OPEN), lambda: fixed or datetime.now(market.ET)
        since = lambda: (now().timestamp() - opened) / 60
        prof = traded = None
        if phase == 'open':
            # one request per name: only for stocks the page can show, the others use the shared volume curve
            show = [s for s in uni if self.eligible(s.replace('-', '.')) and hist.G['price'][s].loc[pd.Timestamp(prev)] > 0.8 * MIN_PRICE]
            self.refresh_profiles(show, prev)
            t = time.time()
            prof = self.profiles(hist, uni, prev)
            traded = self.traded_shares(show, day, since())
            self.timed('shares', t)
        t = time.time()
        try:
            quotes, failed = self.yahoo.quotes(uni)
        except yahoo.RateLimited as e:
            raise ScanError(str(e))
        self.timed('quotes', t)
        fields = ('price', 'open', 'high', 'low', 'prev_close')
        live = {s: q for s, q in quotes.items() if (q['time'] or 0) >= opened and all(q[k] for k in fields)}
        clock = min(now().timestamp(), stamp(day, market.close_time(day)))
        passed, silent = (clock - opened) / 60, [s for s in uni if s not in live]
        waiting = [s for s in silent if s in quotes and 0 < (quotes[s]['time'] or 0) < opened]      # no trade yet today
        if passed >= 10 and len(quotes) >= 0.9 * len(uni) and len(waiting) > 0.95 * len(quotes):
            return None                                 # the calendar expected a session, the market had none
        # in the first minutes some stocks have not opened yet; later nearly all of these busy stocks have traded
        if len(silent) > (0.3 if passed < 10 and len(silent) == len(waiting) else MAX_MISSING) * len(uni):
            raise ScanError(f'Yahoo has no price from today for {len(silent)} of {len(uni)} stocks')
        # the data is as old as the typical quote says, not as new as our request; single thin names may not trade for minutes
        typical = min(float(np.median([q['time'] for q in live.values()])), now().timestamp())
        lag = (clock - typical) / 60
        if lag > LAG_FAIL:
            raise ScanError(f'Yahoo\'s prices are {lag:.0f} minutes old')
        asof, elapsed = datetime.fromtimestamp(typical, market.ET), max((typical - opened) / 60, 0.5)
        for s, q in quotes.items():
            if q['name'] and q['name'] != self.meta['names'].get(s):
                self.meta['names'][s] = self.names[s] = q['name']
        hist, hidden, flagged = self.match_scale(hist, day, prev, live, prof if prof is not None else {})
        if len(silent) + len(hidden) > max(MAX_MISSING, 0.3 if passed < 10 else 0) * len(uni):
            raise ScanError(f"today's prices do not fit the stored history for {len(hidden)} stocks")
        t = time.time()
        bars = {s: dict(open=float(q['open']), price=float(q['price']), volume=float(q['volume']) if q['volume'] else None,
                        high=float(max(q['high'], q['price'])), low=float(min(q['low'], q['price']))) for s, q in live.items() if s not in hidden}
        rows = build(hist, day, self.names, bars, elapsed if phase == 'open' else None, traded, prof)
        self.timed('build', t)
        some = lambda x: ', '.join(x[:5]) + (f' and {len(x) - 5} more' if len(x) > 5 else '')
        empty, still = sum(r['price'] is None for r in rows), []
        if phase == 'open':                             # busy names whose last trade is old: halted, or a stuck quote
            still = sorted(s for s in bars if typical - live[s]['time'] > 900 and ((traded or {}).get(s) or 0) >= F.ACTIVE)
        res = self.finish(day, phase, asof, rows, self.note(
            note, lag > LAG_NOTE and f'Prices are {lag:.0f} minutes old.', empty and f'{empty} stocks have no price.',
            hidden and f"Not shown, today's prices do not fit the stored history: {some(hidden)}.",
            flagged and f'Previous close changed by up to 5% (dividend or small split): {some(flagged)}.',
            still and f'No trade for 15 minutes: {some(still)}.'))
        self.live_hist = hist
        self.save_meta()
        return res

    def view(self, day, note=''):
        """A finished session from daily bars only."""
        rows = build(self.hist, day, self.names)
        return self.finish(day, 'done', market.at(day, market.close_time(day)), rows, self.note(note))

    # answers for the server
    def dates(self):
        out = [d.isoformat() for d in self.hist.dates[-DAYS_SHOWN:]][::-1] if self.hist else []
        if self.latest and self.latest['date'] not in out:
            out.insert(0, self.latest['date'])
        return out[:DAYS_SHOWN]

    def result(self, day=None):
        """Scan result for an ISO date, or the latest. KeyError if the date is not on the list."""
        latest = self.latest
        if day is None or (latest and day == latest['date']):
            return latest
        if day not in self.dates():
            raise KeyError(day)
        with self.lock:
            hist, res = self.past.get(day, (None, None))
            if hist is not self.hist:                   # computed from a history that has been replaced since
                hist, res = self.hist, self.view(date.fromisoformat(day))
                self.past.pop(day, None)
                if len(self.past) >= 12:
                    self.past.pop(next(iter(self.past)))
                self.past[day] = hist, res
            return res

    def restore(self):
        """Last saved result, shown until the first scan is done."""
        try:
            r = json.loads((self.dir / 'last_scan.json').read_text())
            if self.latest is None and r['rows'] and all(k in r for k in ('asof', 'date', 'live', 'phase', 'note')):
                self.latest = r
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def chart(self, symbol, day=None):
        """Daily bars through the date, today's partial bar included, with the 9 EMA. KeyError if the symbol is unknown."""
        if self.hist is None:
            self.loaded.wait(20)                        # right after a start the saved scan is shown before the history is read
        s, latest = symbol.replace('.', '-'), self.latest
        day = day or (latest['date'] if latest else None)
        hist = self.hist
        partial = latest and day == latest['date'] and latest['phase'] != 'done'
        if partial:
            hist = self.live_hist or hist
        if hist is None or day is None or s not in hist.pos:
            raise KeyError(symbol)
        d = date.fromisoformat(day)
        b, ok = hist.bars(s, d - timedelta(1) if partial else d)
        bars = [[hist.dates[i].isoformat(), *(round(float(b[k][j]), 4) for k in PRICE), float(b['volume'][j])] for j, i in enumerate(ok)]
        if partial:
            r = next((r for r in latest['rows'] if r['symbol'] == s.replace('-', '.')), None)
            if r and r['price'] is not None:
                bars.append([day, r['open'], r['high'], r['low'], r['price'], r['volume']])
        ma = pd.Series([x[4] for x in bars], dtype=float).ewm(span=9, adjust=False).mean().round(4).tolist()
        return dict(symbol=symbol, bars=bars, ma=ma, ma_name='9 EMA')

    def close(self):
        if hasattr(self.yahoo, 'close'):
            self.yahoo.close()
        self.guard.close()                              # releases the lock


if __name__ == '__main__':
    e = Engine()
    try:
        r = e.scan()
        print(r['asof'], r['date'], r['phase'], 'universe', r['universe'], 'setups', r['setups'], '|', r['note'])
        print('seconds:', e.log)
        for x in [x for x in r['rows'] if x['setup']][:15]:
            print(f"{x['symbol']:6} {x['setup_name']:14} grade {x['grade']} progress {x['progress']} rvol {x['rvol']} close {x['close_pct']} lod {x['lod_pct']} {x['waiting']}")
    except ScanError as err:
        sys.exit(f'Scan failed: {err}')
    finally:
        e.close()
