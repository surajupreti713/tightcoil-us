"""Runs one scan and writes the dashboard as plain files for GitHub Pages: python export_static.py [--out ../docs/setups] [--force]

data/scan.json              the latest scan, same fields as /api/scan
data/scan-YYYY-MM-DD.json   finished sessions, the last DATES of them
data/bars/SYMBOL.json       completed daily bars; the page adds today's bar from scan.json, so these files change once a day
Nothing is written if the scan fails: the page then keeps the last good scan and shows its age.
"""
import argparse
import json
import shutil
import sys
import time
from datetime import date, datetime
from pathlib import Path

import engine as E
import gates
import market

DATES = 10
SCANS = 4          # a scan that ran into Yahoo's limits continues where it stopped


def dump(path, obj):
    """Write only if the content differs, so unchanged files make no commit."""
    text = json.dumps(obj, separators=(',', ':'), allow_nan=False)
    if not path.exists() or path.read_text() != text:
        path.write_text(text)


def tidy(rows):
    return [{k: round(v, 4) if isinstance(v, float) else v for k, v in r.items()} for r in rows]


def shown(eng, r):
    return eng.eligible(r['symbol']) and (r['price'] is None or r['price'] > E.MIN_PRICE)


def published(out):
    try:
        return json.loads((out / 'data' / 'scan.json').read_text())
    except (OSError, ValueError):
        return {}


def nothing_new(old, now):
    day, phase = market.phase(now)
    return phase == 'done' and old.get('date') == day.isoformat() and old.get('phase') == 'done'


def page(out):
    here = E.HERE
    html = (here / 'index.html').read_text()
    v = str(int(time.time()))
    for a, b in (('<html lang="en">', '<html lang="en" data-static="data/">'), ('href="style.css"', f'href="style.css?v={v}"'), ('src="app.js"', f'src="app.js?v={v}"'),
                 ('<h1>Screener</h1>', '<h1>Setup Screener</h1>\n    <a class="home" href="../">Tight-Coil US</a>'), ('<title>Screener</title>', '<title>Setup Screener: Tight-Coil US</title>')):
        if html.count(a) != 1:
            raise SystemExit(f'index.html changed: {a} not found once')
        html = html.replace(a, b)
    same = lambda n: (out / n).exists() and (out / n).read_bytes() == (here / n).read_bytes()
    old = out / 'index.html'
    # the version stamp changes only when a file does
    strip = lambda s: E.re.sub(r'\?v=\d+', '', s)
    if same('app.js') and same('style.css') and old.exists() and strip(old.read_text()) == strip(html):
        return
    for n in ('app.js', 'style.css'):
        shutil.copyfile(here / n, out / n)
    old.write_text(html)


def bars(hist, sym, through):
    b, ok = hist.bars(sym, through)
    r = lambda x: round(float(x), 2 if x >= 10 else 4)
    return [[hist.dates[i].isoformat(), *(r(b[k][j]) for k in E.PRICE), int(b['volume'][j])] for j, i in enumerate(ok)]


def export(eng, out):
    data = out / 'data'
    (data / 'bars').mkdir(parents=True, exist_ok=True)
    last = eng.latest
    days = eng.dates()[:DATES]
    names, rules = {}, json.dumps({**gates.PARAMS, 'fields': 2})         # older files made with other rules are written again
    rows = lambda r: tidy(x for x in r['rows'] if shown(eng, x))
    for i, d in enumerate(days):
        f = data / f'scan-{d}.json'
        if d == last['date']:
            continue
        # finished days do not change, except the newest ones, whose closing bars Yahoo may still correct
        if i <= 2 or not f.exists() or json.loads(f.read_text()).get('rules') != rules:
            r = eng.result(d)
            dump(f, {**r, 'live': False, 'dates': days, 'rules': rules, 'rows': rows(r)})
        names.update({r['symbol']: 1 for r in json.loads(f.read_text())['rows']})
    names.update({r['symbol']: 1 for r in last['rows'] if shown(eng, r)})
    keep = {f'scan-{d}.json' for d in days if d != last['date']}
    for f in data.glob('scan-*.json'):
        if f.name not in keep:
            f.unlink()
    hist = eng.live_hist if last['phase'] != 'done' and eng.live_hist is not None else eng.hist
    through = date.fromisoformat(last['date'])
    if last['phase'] != 'done':
        through = market.previous(through)
    for s in names:
        y = s.replace('.', '-')
        if y in hist.pos:
            dump(data / 'bars' / f'{s}.json', dict(symbol=s, bars=bars(hist, y, through)))
    for f in (data / 'bars').glob('*.json'):
        if f.stem not in names:
            f.unlink()
    dump(data / 'scan.json', {**last, 'dates': days, 'rules': rules, 'rows': rows(last)})
    page(out)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--out', type=Path, default=E.HERE.parent / 'docs' / 'setups')
    p.add_argument('--data', type=Path, default=E.HERE / 'data')
    p.add_argument('--force', action='store_true', help='scan even if the published page is up to date')
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    if not a.force and nothing_new(published(a.out), datetime.now(market.ET)):
        page(a.out)
        return print('The published page already has the last finished session.')
    eng = E.Engine(a.data)
    try:
        for i in range(SCANS):
            try:
                r = eng.scan()
                break
            except E.ScanError as e:
                print(f'scan {i + 1}: {e}', eng.log, flush=True)
                if i == SCANS - 1:
                    sys.exit('Scan failed. The published page is unchanged.')
                time.sleep(45)
        print(r['asof'], r['phase'], 'universe', r['universe'], 'setups', r['setups'], '|', r['note'], eng.log)
        export(eng, a.out)
    finally:
        eng.close()


if __name__ == '__main__':
    main()
