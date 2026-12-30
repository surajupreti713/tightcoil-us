"""Yahoo data: bars for one name per request, quotes for 200 names per request. All requests run in one helper process, so a stalled connection can be killed without hanging the scan."""
import multiprocessing as mp
import threading
import time

URL = 'https://query2.finance.yahoo.com/v8/finance/chart/'
QUOTE = 'https://query1.finance.yahoo.com/v7/finance/quote'
QUOTE_FIELDS = dict(price='regularMarketPrice', open='regularMarketOpen', high='regularMarketDayHigh', low='regularMarketDayLow',
                    volume='regularMarketVolume', prev_close='regularMarketPreviousClose', time='regularMarketTime', name='longName', avg10='averageDailyVolume10Day', avg90='averageDailyVolume3Month')
THREADS = 8


class RateLimited(RuntimeError):
    pass


def _one(client, job):
    """One symbol -> dict. status: ok, empty (Yahoo knows of no such bars), limited, error."""
    sym, interval, p1, p2 = job
    try:
        if interval == 'quote':                         # sym is a comma list here
            r = client.get(QUOTE, params=dict(symbols=sym, formatted='false'), timeout=12)
            if r.status_code != 200:
                return dict(status='limited' if r.status_code == 429 else 'error')
            got = r.json()['quoteResponse']['result']
            return dict(status='ok', quotes={q['symbol']: {k: q.get(f) for k, f in QUOTE_FIELDS.items()} for q in got})
        r = client.get(URL + sym, params=dict(period1=p1, period2=p2, interval=interval, includePrePost='false', events='div,split'), timeout=12)
        if r.status_code == 429:
            return dict(status='limited')
        if r.status_code == 404:
            return dict(status='empty')
        res = (r.json().get('chart') or {}).get('result')
        if not res:
            return dict(status='empty' if r.status_code < 500 else 'error')
        res = res[0]
        q = (res.get('indicators') or {}).get('quote') or [{}]
        ts = res.get('timestamp') or []
        meta = res.get('meta') or {}
        if not ts or not q[0].get('close'):
            return dict(status='empty', meta=meta)
        ev = res.get('events') or {}
        splits = [(x['date'], x['denominator'] / x['numerator']) for x in (ev.get('splits') or {}).values() if x.get('numerator') and x.get('denominator')]
        return dict(status='ok', meta=meta, ts=ts, splits=splits, **{k: q[0].get(k) or [None] * len(ts) for k in ('open', 'high', 'low', 'close', 'volume')})
    except Exception as e:
        return dict(status='limited' if 'RateLimit' in type(e).__name__ else 'error', error=type(e).__name__)


def _worker(pipe):
    import signal
    from concurrent.futures import ThreadPoolExecutor
    from yfinance.data import YfData
    signal.signal(signal.SIGINT, signal.SIG_IGN)       # Ctrl+C is handled by the server, which then ends this process
    client = YfData()
    with ThreadPoolExecutor(THREADS) as pool:
        while True:
            try:
                jobs = pipe.recv()
            except EOFError:
                return
            pipe.send(list(pool.map(lambda j: _one(client, j), jobs)))


class Yahoo:
    def __init__(self):
        self.proc = self.pipe = None
        self.lock = threading.Lock()

    def close(self):
        if self.proc:
            self.proc.kill()
            self.proc.join(5)
            self.pipe.close()
        self.proc = self.pipe = None

    def _batch(self, jobs, deadline):
        if self.proc is None:
            ctx = mp.get_context('spawn')
            self.pipe, child = ctx.Pipe()
            self.proc = ctx.Process(target=_worker, args=(child,), daemon=True)
            self.proc.start()
            child.close()
        try:
            self.pipe.send(jobs)
            if self.pipe.poll(deadline):
                return self.pipe.recv()
        except (EOFError, OSError):
            pass
        self.close()                                   # stalled or died: a new process serves the next batch
        return [dict(status='error', error='stalled')] * len(jobs)

    def get(self, jobs, size=80, deadline=40, rounds=3, pause=0.25, on_batch=None):
        """jobs: list of (symbol, interval, start, end). -> {symbol: result}. on_batch(results) is called as batches arrive."""
        out, waits = {}, [20, 60]
        with self.lock:
            todo = list(jobs)
            for r in range(rounds):
                again = []
                for i in range(0, len(todo), size):
                    part = todo[i:i + size]
                    while True:
                        got = self._batch(part, deadline)
                        t = time.time()
                        res = {j[0]: {**g, 'at': t} for j, g in zip(part, got)}
                        out.update(res)
                        good = {s: g for s, g in res.items() if g['status'] in ('ok', 'empty')}
                        if on_batch and good:
                            on_batch(good)
                        part = [j for j in part if res[j[0]]['status'] == 'limited']
                        if not part:
                            break
                        if not waits:
                            raise RateLimited('Yahoo is limiting requests')
                        time.sleep(waits.pop(0))
                    again += [j for j in todo[i:i + size] if out[j[0]]['status'] == 'error']
                    time.sleep(pause)
                todo = again
                if not todo:
                    break
                if r < rounds - 1:
                    time.sleep(1 + 2 * r)
        return out

    def quotes(self, syms):
        """-> ({symbol: quote}, number of names whose request failed)."""
        parts = [','.join(syms[i:i + 200]) for i in range(0, len(syms), 200)]
        got, out, failed = self.get([(p, 'quote', 0, 0) for p in parts]), {}, 0
        for p in parts:
            if got[p]['status'] == 'ok':
                out.update(got[p]['quotes'])
            else:
                failed += p.count(',') + 1
        return out, failed
