"""Local web server for the dashboard: python server.py [--port 8790]. Standard library only; reachable from this computer only."""
import argparse
import json
import re
import threading
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import engine as E
import market

STATIC = {'/': ('index.html', 'text/html'), '/index.html': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'),
          '/style.css': ('style.css', 'text/css')}      # nothing else on disk can be requested
SYMBOL = re.compile(r'[A-Z]{1,5}([.-][A-Z])?')
DATE = re.compile(r'\d{4}-\d{2}-\d{2}')
RESCAN = 150          # seconds between scans while the market is open
WATCHED = 400         # a page counts as open if it asked for data within this many seconds (it polls at most every 300)


class Scanner(threading.Thread):
    """Runs scans one at a time. Started by start(), by /api/refresh, by itself while a page is open, and once each evening."""

    def __init__(self, eng, clock=lambda: datetime.now(market.ET)):
        super().__init__(daemon=True)
        self.eng, self.clock = eng, clock
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.scanning, self.asked, self.ended, self.fails, self.error = False, 0.0, 0.0, 0, ''

    def request(self):
        """Mark a scan as running at once. False if one already is: scans never stack."""
        with self.lock:
            if self.scanning:
                return False
            self.scanning = True
        self.wake.set()
        return True

    def due(self):
        now, r = time.time(), self.eng.latest
        if now - self.ended < RESCAN * 2 ** min(max(self.fails - 1, 0), 4):
            return False
        clock = self.clock()
        day, phase = market.phase(clock)
        evening = phase == 'done' and day == clock.date()   # once, page or no page: today's bars cost 30 requests now, thousands tomorrow
        if now - self.asked > WATCHED and not evening:
            return False
        if r and f'No trades reported for {day}' in r['note'] and now - self.ended < 1800:
            return False                                # an unplanned market holiday: look again only now and then
        return r is None or phase == 'open' or (r['date'], r['phase']) != (day.isoformat(), phase)

    def run(self):
        while True:
            if not self.wake.wait(5) and not (self.due() and self.request()):
                continue
            self.wake.clear()
            try:
                self.eng.scan()
                self.error, self.fails = '', 0
            except E.ScanError as e:
                self.error, self.fails = str(e), self.fails + 1
            except Exception as e:
                traceback.print_exc()
                self.error, self.fails = f'unexpected problem ({type(e).__name__})', self.fails + 1
            self.ended = time.time()
            with self.lock:
                self.scanning = False


def scan_answer(scanner, day=None):
    eng = scanner.eng
    r = eng.result(day)
    latest = r is eng.latest
    if r is None:
        r = dict(asof=None, date=None, live=False, source='Yahoo', universe=0, setups=0, note='', rows=[])
    today, phase = market.phase(scanner.clock())
    note = r['note']
    if latest and scanner.error:
        note = f'Last scan failed: {scanner.error}. {note}'.strip()
    return {**r, 'live': latest and r['live'] and phase == 'open' and r['date'] == today.isoformat(),
            'scanning': latest and scanner.scanning, 'dates': eng.dates(), 'note': note}


class Handler(BaseHTTPRequestHandler):
    scanner = None
    protocol_version = 'HTTP/1.1'
    timeout = 30

    def log_message(self, *a):
        pass

    def send(self, code, body, kind='application/json'):
        if not isinstance(body, bytes):
            body = json.dumps(body, allow_nan=False).encode()
        self.send_response(code)
        for k, v in (('Content-Type', kind + '; charset=utf-8'), ('Content-Length', len(body)), ('Cache-Control', 'no-store'),
                     ('X-Content-Type-Options', 'nosniff'), ('X-Frame-Options', 'DENY'), ('Cross-Origin-Resource-Policy', 'same-origin')):
            self.send_header(k, str(v))
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def error(self, code, text):
        self.close_connection = True
        self.send(code, {'error': text})

    def allowed(self):
        """Only this computer's own page: blocks other sites that point a name at 127.0.0.1 or send requests across sites."""
        port = self.server.server_address[1]
        hosts = {f'127.0.0.1:{port}', f'localhost:{port}'}
        origin, site = self.headers.get('Origin'), self.headers.get('Sec-Fetch-Site')
        if self.headers.get('Host') not in hosts:
            self.error(403, 'unexpected host')
        elif self.command != 'GET' and (origin not in (None, *('http://' + h for h in hosts)) or site not in (None, 'same-origin', 'none')):
            self.error(403, 'cross-site request refused')
        else:
            return True
        return False

    def do_GET(self):
        if not self.allowed():
            return
        u = urlsplit(self.path)
        if u.path in STATIC:
            name, kind = STATIC[u.path]
            return self.send(200, (E.HERE / name).read_bytes(), kind)
        if u.path not in ('/api/scan', '/api/bars'):
            return self.error(404, 'not found')
        q = {k: v[-1] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        day, sym = q.get('date'), q.get('symbol', '')
        if day is not None and not DATE.fullmatch(day):
            return self.error(400, 'date must look like 2026-12-30')
        eng, self.scanner.asked = self.scanner.eng, time.time()
        if day is not None and day not in eng.dates():
            return self.error(404, 'no scan for this date')
        try:
            if u.path == '/api/scan':
                return self.send(200, scan_answer(self.scanner, day))
            if not SYMBOL.fullmatch(sym):
                return self.error(400, 'symbol must be a US ticker')
            return self.send(200, eng.chart(sym, day))
        except KeyError:
            self.error(404, 'no data for this symbol' if u.path == '/api/bars' else 'no scan for this date')
        except E.ScanError as e:
            self.error(503, str(e))

    def do_POST(self):
        if not self.allowed():
            return
        self.close_connection = True                    # a body, if any, is ignored
        if urlsplit(self.path).path != '/api/refresh':
            return self.error(404, 'not found')
        self.scanner.asked = time.time()
        self.scanner.request()
        self.send(200, {'ok': True})


def serve(eng, port, clock=None):
    """-> (http server, scanner), not started."""
    scanner = Scanner(eng, clock) if clock else Scanner(eng)
    http = ThreadingHTTPServer(('127.0.0.1', port), type('Bound', (Handler,), {'scanner': scanner}))
    http.daemon_threads = True
    return http, scanner


def main():
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument('--port', type=int, default=8790)
    eng = E.Engine()
    http, scanner = serve(eng, a.parse_args().port)
    eng.restore()
    scanner.start()
    scanner.request()
    print(f'Dashboard: http://127.0.0.1:{http.server_address[1]}  (Ctrl+C stops it)', flush=True)
    try:
        http.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        eng.close()


if __name__ == '__main__':
    main()
