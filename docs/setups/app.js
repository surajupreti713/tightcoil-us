'use strict';
// Data comes only from GET /api/scan, GET /api/bars and POST /api/refresh, or, on the published page, from the files export_static.py writes.
// Server text is only ever inserted with textContent / setAttribute, never as HTML.

const $ = id => document.getElementById(id);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
const setText = (id, t) => { const e = $(id); if (e.textContent !== t) e.textContent = t; };
const num = v => typeof v === 'number' && Number.isFinite(v) ? v : null;
const str = v => v == null ? '' : String(v);
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const DASH = '\u2014', MINUS = '\u2212';

// ---------- thresholds and formatting ----------
const ROW_H = 32, SCAN_MS = 2e3, IDLE_MS = 300e3;
const STATIC = document.documentElement.dataset.static || '';   // folder with the published files, empty when served by server.py
const LIVE_MS = STATIC ? 300e3 : 60e3, STALE_MIN = STATIC ? 75 : 10;
const MIN_PRICE = 10;      // only stocks priced above this are shown, by the price on the shown date
const EXCHANGES = ['NYSE', 'Nasdaq'];
// weekly options are required too; a stock whose exchange or options are not known is shown
const wanted = (o, r) => (r.price == null || r.price > MIN_PRICE) && o.weekly !== false && (!o.exchange || EXCHANGES.includes(o.exchange));
const FILTER = `NYSE and Nasdaq, weekly options, over $${MIN_PRICE}`;
const RVOL_TICK = 1.5, RVOL_MAX = 3;
const GATES = [['trend', 'Trend'], ['momentum', 'Momentum'], ['base', 'Base'], ['contraction', 'Contraction']];

const pct = v => v == null ? DASH : Math.round(v) + '%';
const signed = (v, d = 2) => v == null ? DASH : (v < 0 ? MINUS : '+') + Math.abs(v).toFixed(d) + '%';
const price = v => v == null ? DASH : v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: v < 1 ? 4 : 2 });
const vol = v => v == null ? DASH : v >= 1e9 ? (v / 1e9).toFixed(2) + 'B' : v >= 1e6 ? (v / 1e6).toFixed(2) + 'M' : v >= 1e3 ? (v / 1e3).toFixed(0) + 'K' : String(Math.round(v));
const dayFmt = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', month: 'short', day: 'numeric', year: 'numeric' });
const day = s => { const d = new Date(s + 'T00:00:00Z'); return isNaN(d) ? str(s) : dayFmt.format(d); };
const etFmt = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
const et = s => { const d = new Date(s); return s && !isNaN(d) ? etFmt.format(d) + ' ET' : null; };

// Red-orange -> amber -> lime -> green, by share of the requirement met (0..1).
const RAMP = [[0, 239, 68, 68], [.4, 249, 100, 42], [.6, 249, 115, 22], [.7, 234, 179, 8], [.76, 205, 191, 18], [.85, 163, 204, 22], [.97, 34, 197, 94]];
function ramp(t) {
  if (t == null) return '#8b97a9';
  t = clamp(t, 0, .97);
  let i = 1; while (i < RAMP.length - 1 && t > RAMP[i][0]) i++;
  const a = RAMP[i - 1], b = RAMP[i], k = (t - a[0]) / (b[0] - a[0]);
  return `rgb(${[1, 2, 3].map(j => Math.round(a[j] + (b[j] - a[j]) * k)).join(',')})`;
}
// Grade: one blue hue, dark = low, light = high.
const BLUES = [[27, 100, 190], [81, 156, 237], [204, 227, 253]];
function gradeColor(g) {
  if (g == null) return null;
  const t = clamp(g / 100, 0, 1) * 2, i = Math.min(1, Math.floor(t)), k = t - i;
  return `rgb(${[0, 1, 2].map(j => Math.round(BLUES[i][j] + (BLUES[i + 1][j] - BLUES[i][j]) * k)).join(',')})`;
}

// The four triggers. `label` is also the start of the "waiting on" text.
// Arc position: the ratio gauges put the required value at 60% of the arc.
const arc = (v, need, top) => v <= need ? .6 * Math.max(0, v) / need : .6 + .4 * Math.min(1, (v - need) / (top - need));
const TRIGGERS = [
  { label: 'Above prev high', key: 'above_pct', need: 0, tick: .5, sub: r => r.prev_high == null ? 'prev high unknown' : '> $' + price(r.prev_high), show: v => signed(v), pos: v => clamp((v + 5) / 10, 0, 1), met: v => v > 0, share: v => clamp(.72 + v * .1, 0, .8) },
  { label: 'Close', key: 'close_pct', need: 70, top: 100 },
  { label: 'Body', key: 'body_pct', need: 100, top: 200 },
  { label: 'Range', key: 'range_pct', need: 70, top: 140 },
].map(t => ({ tick: .6, sub: () => `\u2265 ${t.need}%`, show: pct, pos: v => arc(v, t.need, t.top), met: v => v >= t.need, share: v => clamp(v / t.need, 0, .95), ...t }));

const waitIndex = r => TRIGGERS.findIndex(t => r.waiting.startsWith(t.label));
// The scan's own "waiting on" decides rounding cases such as "Close 70% / 70%".
function isMet(r, i) {
  const v = r[TRIGGERS[i].key];
  const w = waitIndex(r);
  if (w === i) return false;
  if (v == null) return null;
  if (w > i || (w < 0 && r.progress != null && r.progress >= 100 && !r.waiting)) return true;
  return TRIGGERS[i].met(v);
}
function waitingFromValues(r) {
  for (const t of TRIGGERS) {
    const v = r[t.key];
    if (v == null) return 'No data';
    if (!t.met(v)) return t.need ? `${t.label} ${pct(v)} / ${t.need}%` : t.label;
  }
  return '';
}

// ---------- columns ----------
const COLS = [
  { k: 'symbol', t: 'SYMBOL', n: 'Symbol', w: 72, l: 1, on: 1, fixed: 1 },
  { k: 'strength', t: 'STRENGTH', n: 'Strength', w: 86, on: 1, f: v => v.toFixed(0) },
  { k: 'grade', t: 'GRADE', n: 'Grade', w: 62, on: 1, f: pct },
  { k: 'progress', t: 'PROGRESS', n: 'Progress', w: 118, on: 1 },
  { k: 'rvol', t: 'RVOL', n: 'RVOL', w: 68, on: 1, f: v => v.toFixed(2) },
  { k: 'close_pct', t: 'CLOSE %', n: 'Close %', w: 72, on: 1, f: pct },
  { k: 'lod_pct', t: '% from LoD', n: '% from LoD', w: 90, on: 1, f: pct },
  { k: 'waiting', t: 'WAITING ON', n: 'Waiting on', w: 142, l: 1, on: 1 },
  { k: 'setup_name', t: 'SETUP', n: 'Setup name', w: 110, l: 1 },
  { k: 'price', t: 'PRICE', n: 'Price', w: 84, f: price },
  { k: 'chg_pct', t: 'CHG %', n: 'Change %', w: 78, f: v => signed(v) },
  { k: 'above_pct', t: 'VS PREV HIGH', n: 'Versus previous high', w: 112, f: v => signed(v) },
  { k: 'body_pct', t: 'BODY %', n: 'Body %', w: 76, f: pct },
  { k: 'range_pct', t: 'RANGE %', n: 'Range %', w: 82, f: pct },
];
const colBy = Object.fromEntries(COLS.map(c => [c.k, c]));
const isText = k => !!colBy[k].l;
let shown = new Set(COLS.filter(c => c.on).map(c => c.k));
try {
  const s = JSON.parse(localStorage.getItem('screener.cols'));
  if (Array.isArray(s)) shown = new Set(['symbol', ...s.filter(k => colBy[k])]);
  if (!localStorage.getItem('screener.strength')) { shown.add('strength'); localStorage.setItem('screener.strength', '1'); if (Array.isArray(s)) localStorage.setItem('screener.cols', JSON.stringify([...shown])); }   // new column, shown once to everyone
} catch { /* storage unavailable: defaults */ }

// ---------- state ----------
const S = {
  data: null, rows: [], bySym: new Map(), view: [], tab: 'setups', scope: 'setups', q: '',
  sort: [{ k: 'strength', d: -1 }], sel: null, date: null, seq: 0, loading: false, error: null,
  timer: 0, due: 0, scanStart: 0,
};

// ---------- loading ----------
async function getJSON(url, opt = {}, ms = 30e3) {
  const c = new AbortController(), t = setTimeout(() => c.abort(), ms);
  try {
    const r = await fetch(url, { cache: 'no-store', ...opt, signal: c.signal });
    let j = null;
    try { j = await r.json(); } catch (e) { if (c.signal.aborted) throw e; }
    if (!r.ok) throw new Error(j && j.error ? str(j.error).slice(0, 200) : `server answered ${r.status}`);
    if (!j || typeof j !== 'object') throw new Error('the server sent an unreadable answer');
    return j;
  } catch (e) {
    if (e.name === 'AbortError') throw new Error('the server took too long');
    if (e instanceof TypeError) throw new Error('the server is not reachable');
    throw e;
  } finally { clearTimeout(t); }
}

// the published page has files instead of a server; the minute in the address gets past the site's 10-minute cache
const file = name => getJSON(`${STATIC}${name}.json?t=${Math.floor(Date.now() / 60e3)}`);
const getScan = date => STATIC ? file(date ? 'scan-' + date : 'scan') : getJSON('/api/scan' + (date ? '?date=' + encodeURIComponent(date) : ''));
async function getBars(sym, date) {
  if (!STATIC) return getJSON(`/api/bars?symbol=${encodeURIComponent(sym)}` + (date ? `&date=${encodeURIComponent(date)}` : ''));
  const r = S.bySym.get(sym), v = (S.data.rows.find(o => o && o.symbol === sym) || {}).volume;
  const bars = (await file('bars/' + encodeURIComponent(sym))).bars.filter(b => b[0] <= date);
  if (r && r.price != null && (!bars.length || bars[bars.length - 1][0] < date)) bars.push([date, r.open, r.high, r.low, r.price, v]);
  let e = null;
  return { bars, ma: bars.map(b => e = e == null ? b[4] : e + (b[4] - e) * .2), ma_name: '9 EMA' };
}

const NUMS = ['grade', 'progress', 'rvol', 'close_pct', 'lod_pct', 'price', 'prev_high', 'above_pct', 'body_pct', 'range_pct', 'chg_pct', 'open', 'high', 'low', 'year_high_pct', 'fast_mid', 'mid_slow'];
function cleanRow(o) {
  if (!o || !o.symbol) return null;
  const r = { symbol: str(o.symbol), name: str(o.name), setup: o.setup === true, setup_name: str(o.setup_name), gates: o.gates || {}, gate_notes: o.gate_notes || {} };
  for (const k of NUMS) r[k] = num(o[k]);
  r.waiting = o.waiting == null ? waitingFromValues(r) : str(o.waiting);
  return r;
}

// Strength 0-100, setups only: the average rank among the day's setups on three things known before the open: closeness to the
// 1-year closing high, 9 EMA above 21 EMA and 21 EMA above 50 EMA (both in ATR). In our test of past setups these were the
// only factors that went with better results; volume and Grade did not.
const STRENGTH = ['year_high_pct', 'fast_mid', 'mid_slow'];
function rankStrength(rows) {
  const s = rows.filter(r => r.setup && STRENGTH.every(k => r[k] != null)), n = s.length;
  for (const r of rows) r.strength = null;
  for (const r of s) {
    const share = k => { let below = 0, same = 0; for (const o of s) { if (o[k] < r[k]) below++; else if (o[k] === r[k]) same++; } return n > 1 ? (below + (same - 1) / 2) / (n - 1) : 1; };
    r.strength = 100 * STRENGTH.reduce((a, k) => a + share(k), 0) / STRENGTH.length;
  }
}

async function load(date = S.date) {
  const seq = ++S.seq;
  clearTimeout(S.timer);
  S.loading = true;
  $('main').classList.toggle('loading', !!S.data && date !== S.date);
  renderStatus(); renderState();
  try {
    const d = await getScan(date);
    if (seq !== S.seq) return;
    if (!Array.isArray(d.rows)) throw new Error('the scan has no rows field');
    S.date = date; S.error = null; S.data = d;
    S.bySym = new Map();
    for (const o of d.rows) { const r = cleanRow(o); if (r && wanted(o, r) && !S.bySym.has(r.symbol)) S.bySym.set(r.symbol, r); }
    S.rows = [...S.bySym.values()];
    rankStrength(S.rows);
    if (S.sel != null && !S.bySym.has(S.sel)) S.sel = null;
    if (!d.scanning) S.scanStart = 0; else if (!S.scanStart) S.scanStart = Date.now();
  } catch (e) {
    if (seq !== S.seq) return;
    S.error = e.message;           // earlier data and its date stay on screen
    S.failedDate = date;
  }
  S.loading = false;
  $('main').classList.remove('loading');
  schedule();
  update();
}

function schedule() {
  clearTimeout(S.timer);
  const d = S.data;
  let ms = null;
  if (S.error) ms = LIVE_MS;
  else if (d && d.scanning) ms = SCAN_MS;
  else if (d && !S.date) ms = d.live ? LIVE_MS : IDLE_MS;   // past dates do not change
  S.due = ms == null ? Infinity : Date.now() + ms;
  if (ms != null) S.timer = setTimeout(tick, ms);
}
const tick = () => { if (!document.hidden) load(); };
document.addEventListener('visibilitychange', () => { if (!document.hidden && !S.loading && Date.now() >= S.due) load(); });

async function refresh() {
  if (S.date || STATIC) return load();       // a past date or the published page: only fetch it again
  $('refresh').disabled = true;
  try {
    await getJSON('/api/refresh', { method: 'POST' });
    if (S.data) S.data.scanning = true;
    S.scanStart = Date.now();
    renderStatus();
    S.seq++;                       // drop any answer from before the rescan
    S.loading = false;
    clearTimeout(S.timer);
    S.due = Date.now() + 700;
    S.timer = setTimeout(tick, 700);
  } catch (e) {
    S.error = 'rescan did not start: ' + e.message;
    S.failedDate = S.date;
    schedule(); renderStatus(); renderState();
  }
}

// ---------- filter + sort ----------
function compare(a, b) {
  for (const { k, d } of S.sort) {
    let x = a[k], y = b[k];
    if (isText(k)) {
      x = x || null; y = y || null;
      if (k === 'waiting') { x = x || ''; y = y || ''; }
    }
    if (x === y) continue;
    if (x == null) return 1;       // missing values stay last in both directions
    if (y == null) return -1;
    const c = isText(k) ? x.localeCompare(y) : x - y;
    if (c) return c * d;
  }
  return 0;                        // stable: ties keep the scan's order
}
const matches = r => !S.q || r.symbol.toLowerCase().includes(S.q) || (' ' + r.name.toLowerCase()).includes(' ' + S.q);   // names match from the start of a word
function computeView() {
  const setups = S.tab === 'setups' || (S.tab === 'map' && S.scope === 'setups');
  const v = S.rows.filter(r => (!setups || r.setup) && matches(r)).sort(compare);
  if (S.q) {                       // ticker matches ahead of name matches
    const rank = r => { const s = r.symbol.toLowerCase(); return s === S.q ? 0 : s.startsWith(S.q) ? 1 : s.includes(S.q) ? 2 : 3; };
    v.sort((a, b) => rank(a) - rank(b));
  }
  S.view = v;
}

function update() {
  computeView();
  if (S.sel == null && S.view.length) S.sel = S.view[0].symbol;
  renderStatus(); renderDates(); renderTabs(); renderList(); renderDetail();
}
function renderList() { renderState(); if (S.tab === 'map') drawMap(); else renderTable(true); }

// ---------- header ----------
function renderStatus() {
  const d = S.data, live = $('live'), scanning = !!(d && d.scanning);
  live.className = 'live' + (scanning || (S.loading && !d) ? ' busy' : d && d.live && !S.error && $('stale').hidden ? ' on' : '');
  const long = scanning && S.scanStart && Date.now() - S.scanStart > 10 * 60e3;
  setText('live', !d ? (S.loading ? 'Loading' : 'Offline') : scanning ? (long ? 'Still scanning after 10 min' : 'Scanning') : S.error ? 'Not updating' : STATIC ? 'Updated about every 30 min in market hours' : d.live ? 'Live' : 'Not live');
  const t = d && et(d.asof);
  setText('asof', 'As of: ' + (t || (d ? 'time not given' : 'no data yet')));
  setText('source', d && d.source ? 'Source: ' + str(d.source) : '');
  const age = d && d.live && t ? Math.floor((Date.now() - new Date(d.asof)) / 60e3) : 0;
  $('stale').hidden = age < STALE_MIN;
  setText('stale', age >= STALE_MIN ? `Stale: ${age < 120 ? age + ' min' : age < 2880 ? Math.round(age / 60) + ' hours' : Math.round(age / 1440) + ' days'} old` : '');
  $('banner').hidden = !(S.error && d);
  if (S.error && d) setText('banner-text', `Could not update${S.failedDate !== S.date && S.failedDate ? ' to ' + day(S.failedDate) : ''}: ${S.error}. Showing data from ${t || 'the last good scan'}.`);
  $('note').hidden = !(d && d.note);
  setText('note', d ? str(d.note) : '');
  $('refresh').disabled = S.loading || scanning;
  $('refresh').title = S.date ? 'Fetch this date again' : STATIC ? 'Load the newest published scan' : 'Rescan now. While the market is open, a new scan runs about every 2.5 minutes.';
}
setInterval(renderStatus, 20e3);   // keeps the age honest between loads

let dateKey = '';
function renderDates() {
  const d = S.data, s = $('date');
  if (!d) return;
  const list = Array.isArray(d.dates) ? d.dates.map(str) : [], cur = str(d.date);
  if (cur && !list.includes(cur)) list.unshift(cur);
  const key = list.join();
  if (key !== dateKey) {           // leave an open menu alone when nothing changed
    dateKey = key;
    s.replaceChildren(...list.map(x => { const o = el('option', '', day(x)); o.value = x; return o; }));
  }
  s.disabled = !list.length;
  s.value = cur;
}
function renderTabs() {
  const has = !!S.data;
  setText('n-all', has ? '\u00b7' + S.rows.length : '');
  const n = S.rows.reduce((a, r) => a + r.setup, 0);
  setText('n-setups', has ? '\u00b7' + n : '');
  setText('n-map', has ? '\u00b7' + (S.scope === 'all' ? S.rows.length : n) : '');
  document.querySelectorAll('[data-tab]').forEach(b => b.setAttribute('aria-pressed', b.dataset.tab === S.tab));
  document.querySelectorAll('[data-scope]').forEach(b => b.setAttribute('aria-pressed', b.dataset.scope === S.scope));
  const map = S.tab === 'map';
  $('map').hidden = !map; $('grid').hidden = map; $('table-bar').hidden = map;
  $('copy').disabled = !S.view.length;
}

let stateAct = null;
function renderState() {
  let text = '', btn = '', act = null;
  const d = S.data;
  if (!d) {
    if (S.error) { text = `Could not load the scan: ${S.error}.`; btn = 'Retry'; act = () => load(); }
    else text = 'Loading the scan';
  } else if (!S.rows.length) {
    text = d.scanning ? 'The first scan is running. Rows appear here when it finishes.' : `No stocks in the scan for ${day(str(d.date))}.`;
  } else if (!S.view.length) {
    if (S.q) {
      const n = S.rows.filter(matches).length;
      text = `Nothing matches "${$('search').value.trim()}"${n ? ' among the setups' : ''}.`;
      if (n) { btn = `Show ${n} in All`; act = () => { if (S.tab === 'map') S.scope = 'all'; else S.tab = 'all'; update(); }; }
      else { btn = 'Clear search'; act = () => { $('search').value = ''; S.q = ''; update(); }; }
    } else { text = 'No stock passes all setup rules in this scan.'; btn = 'Show all stocks'; act = () => { if (S.tab === 'map') S.scope = 'all'; else S.tab = 'all'; update(); }; }
  }
  $('state').hidden = !text; setText('state-text', text);
  $('state-btn').hidden = !btn; setText('state-btn', btn); stateAct = act;
}

// ---------- table (only the visible rows exist in the page) ----------
function renderHead() {
  const cols = COLS.filter(c => shown.has(c.k)), last = cols[cols.length - 1];
  $('cg').replaceChildren(...cols.map(c => { const e = el('col'); if (c !== last || !c.l) e.style.width = c.w + 'px'; return e; }));
  $('grid').firstElementChild.style.minWidth = cols.reduce((a, c) => a + c.w, 0) + 'px';
  const focus = document.activeElement && document.activeElement.dataset.sort;
  const tr = el('tr'); tr.setAttribute('role', 'row');
  for (const c of cols) {
    const th = el('th', c.l ? 'l' : ''), i = S.sort.findIndex(s => s.k === c.k);
    th.setAttribute('role', 'columnheader');
    const b = el('button', '', c.t + (i < 0 ? '' : (S.sort.length > 1 ? ' ' + (i + 1) : '') + (S.sort[i].d < 0 ? ' \u25be' : ' \u25b4')));
    b.type = 'button'; b.dataset.sort = c.k; b.title = `Sort by ${c.n}. Shift-click adds a second sort.`;
    if (i >= 0) th.setAttribute('aria-sort', S.sort[i].d < 0 ? 'descending' : 'ascending');
    th.append(b); tr.append(th);
    if (focus === c.k) setTimeout(() => b.focus());
  }
  $('thead').replaceChildren(tr);
}
function cell(r, c) {
  const v = r[c.k], td = el('td', c.l ? 'l' : '');
  td.setAttribute('role', 'gridcell');
  if (c.k === 'progress' && v != null) {
    const w = el('div', 'pb'), i = el('i'), b = el('b'), s = el('span', '', pct(v));
    b.style.width = clamp(v, 0, 100) + '%'; b.style.background = s.style.color = ramp(v / 100);
    i.append(b); w.append(i, s); td.append(w);
  } else if (v == null || v === '') { td.textContent = DASH; if (c.k !== 'waiting') td.classList.add('nil'); }
  else td.textContent = c.f ? c.f(v) : v;
  if (c.k === 'grade') td.classList.add('grade');
  if (c.k === 'symbol' && r.name) td.title = r.name;
  if (c.k === 'strength' && v != null) td.title = `Rank among this day's setups by trend. Close is ${pct(r.year_high_pct)} of the 1-year closing high, 9 EMA ${r.fast_mid.toFixed(1)} ATR over the 21, 21 EMA ${r.mid_slow.toFixed(1)} ATR over the 50.`;
  return td;
}
let drawn = '';
function renderTable(force) {
  const g = $('grid');
  if (g.hidden) return;
  const n = S.view.length, h = g.clientHeight || 600;
  const a = clamp(Math.floor(g.scrollTop / ROW_H / 8) * 8 - 8, 0, Math.max(0, n - 1)), b = Math.min(n, a + Math.ceil(h / ROW_H) + 24);   // redraws once per 8 rows
  const key = a + ':' + b;
  if (!force && key === drawn) return;
  drawn = key;
  const cols = COLS.filter(c => shown.has(c.k)), out = [];
  const spacer = px => { const tr = el('tr'), td = el('td', 'spacer'); tr.setAttribute('role', 'presentation'); td.colSpan = cols.length; td.style.height = px + 'px'; tr.append(td); return tr; };
  if (a) out.push(spacer(a * ROW_H));
  for (let i = a; i < b; i++) {
    const r = S.view[i], tr = el('tr', 'r' + (r.symbol === S.sel ? ' sel' : ''));
    tr.id = 'row-' + i; tr.dataset.i = i;
    tr.setAttribute('role', 'row'); tr.setAttribute('aria-rowindex', i + 2); tr.setAttribute('aria-selected', r.symbol === S.sel);
    for (const c of cols) tr.append(cell(r, c));
    out.push(tr);
  }
  if (b < n) out.push(spacer((n - b) * ROW_H));
  $('tbody').replaceChildren(...out);
  g.setAttribute('aria-rowcount', n + 1);
  const si = selIndex();
  if (si >= a && si < b) g.setAttribute('aria-activedescendant', 'row-' + si); else g.removeAttribute('aria-activedescendant');
  setText('rowinfo', S.data ? `${n} shown: ${FILTER}` : '');
}
const selIndex = () => S.view.findIndex(r => r.symbol === S.sel);
let raf = 0;
$('grid').addEventListener('scroll', () => { if (!raf) raf = requestAnimationFrame(() => { raf = 0; renderTable(); }); }, { passive: true });

function select(sym, reveal) {
  S.sel = sym;
  if (S.tab === 'map') drawMap();
  else {
    if (reveal) {
      const g = $('grid'), y = selIndex() * ROW_H, view = g.clientHeight - 30;
      if (y < g.scrollTop) g.scrollTop = y; else if (y + ROW_H > g.scrollTop + view) g.scrollTop = y + ROW_H - view;
    }
    renderTable(true);
  }
  renderDetail();
}
function move(step) {
  const n = S.view.length; if (!n) return;
  const i = selIndex();
  select(S.view[i < 0 ? 0 : clamp(i + step, 0, n - 1)].symbol, true);
}

// ---------- detail ----------
const NS = 'http://www.w3.org/2000/svg';
const svg = (tag, at) => { const e = document.createElementNS(NS, tag); for (const k in at) e.setAttribute(k, at[k]); return e; };
const ARC = 'M 14 72 A 56 56 0 0 1 126 72', ARC_LEN = Math.PI * 56;
const gateEls = GATES.map(([k, label]) => {
  const g = el('span', 'gate'); g.tabIndex = 0; g.setAttribute('role', 'note');
  const p = el('span'), b = el('b', '', label + ': '), t = el('span'); p.append(b, t);
  $('gates').append(g); $('gate-notes').append(p);
  return { k, label, g, t };
});
const gaugeEls = TRIGGERS.map(t => {
  const box = el('div', 'gauge'), sub = el('small'), s = svg('svg', { viewBox: '0 0 140 82', 'aria-hidden': 'true' });
  const fill = svg('path', { d: ARC, fill: 'none', 'stroke-width': 10, 'stroke-linecap': 'round' });
  const a = Math.PI * (1 - t.tick), c = Math.cos(a), n = Math.sin(a);
  const tx = svg('text', { x: 70, y: 66 });
  s.append(svg('path', { d: ARC, fill: 'none', stroke: '#1b2535', 'stroke-width': 10, 'stroke-linecap': 'round' }), fill,
    svg('line', { x1: 70 + 47 * c, y1: 72 - 47 * n, x2: 70 + 67 * c, y2: 72 - 67 * n, stroke: '#fff', 'stroke-width': 2 }), tx);
  const st = el('small');
  box.append(el('b', '', t.label), sub, s, st); $('gauges').append(box);
  return { sub, fill, tx, st };
});

function renderDetail() {
  const r = S.sel && S.bySym.get(S.sel);
  $('d-empty').hidden = !!r; $('d-body').hidden = !r;
  if (!r) {
    setText('d-empty', S.sel && S.data ? `${S.sel} is not in this scan. Select another stock.` : S.data ? 'Select a stock to see its setup.' : '');
    return;
  }
  const d = S.data;
  setText('d-sym', r.symbol); setText('d-name', r.name);
  setText('d-setup', r.setup ? r.setup_name || 'Setup' : 'Not a setup');
  setText('d-live', d.live ? 'Live' : day(str(d.date)));
  setText('d-price', r.price == null ? 'No price' : `$${price(r.price)} ${r.chg_pct == null ? '' : signed(r.chg_pct)}`);
  const out = S.view.length > 0 && selIndex() < 0;
  $('d-msg').hidden = !out; setText('d-msg', out ? `${r.symbol} is not in the list on the left right now.` : '');
  for (const { k, label, g, t } of gateEls) {
    const v = r.gates[k], word = v === true ? 'passed' : v === false ? 'not passed' : 'unknown', note = str(r.gate_notes[k]);
    g.className = 'gate' + (v === true ? ' on' : '');
    g.textContent = (v === true ? '' : v === false ? '\u2715 ' : '? ') + label;
    g.setAttribute('aria-label', `${label}: ${word}`);
    g.dataset.tip = `${label} ${word}` + (note ? `. ${note}` : '');
    t.textContent = note || (v == null ? 'No data' : word[0].toUpperCase() + word.slice(1));
  }
  const p = r.progress, c = ramp(p == null ? null : p / 100), w = p == null ? 0 : clamp(p, 0, 100);
  setText('tpct', p == null ? 'No data' : pct(p));
  const tp = $('tpct'); tp.style.color = c; tp.style.marginLeft = w + '%'; tp.style.transform = `translateX(${w > 93 ? '-100%' : w < 7 ? '0' : '-50%'})`;
  const f = $('tfill'); f.style.width = w + '%'; f.style.backgroundColor = c; f.style.boxShadow = w >= 100 ? '0 0 8px ' + c : '';
  if (p == null) $('tbar').removeAttribute('aria-valuenow'); else $('tbar').setAttribute('aria-valuenow', Math.round(w));
  $('tbar').setAttribute('aria-valuetext', p == null ? 'No data' : pct(p) + (r.waiting ? ', waiting on ' + r.waiting : ', all triggers met'));
  TRIGGERS.forEach((t, i) => {
    const e = gaugeEls[i], v = r[t.key], met = isMet(r, i), x = v == null ? 0 : t.pos(v);
    const col = v == null ? '#8b97a9' : met ? '#22c55e' : ramp(t.share(v));
    e.sub.textContent = t.sub(r);
    e.fill.setAttribute('stroke', col); e.fill.setAttribute('stroke-dasharray', `${ARC_LEN * x} 999`);
    e.fill.style.display = x > .002 ? '' : 'none';
    e.fill.style.filter = met ? 'drop-shadow(0 0 3px #22c55e90)' : '';
    e.tx.textContent = v == null ? DASH : t.show(v); e.tx.setAttribute('fill', col);
    e.st.textContent = v == null ? 'No data' : met ? 'Met' : t.met(v) || t.show(v) === t.need + '%' ? 'Just under' : 'Not met';
    e.st.previousElementSibling.setAttribute('aria-hidden', 'true');
    e.st.setAttribute('aria-label', `${t.show(v)}, ${e.st.textContent}`);
  });
  const rc = r.rvol == null ? '#8b97a9' : r.rvol >= RVOL_TICK ? '#22c55e' : ramp(Math.min(.95, r.rvol / RVOL_TICK));
  $('rv-fill').style.width = clamp((r.rvol || 0) / RVOL_MAX, 0, 1) * 100 + '%'; $('rv-fill').style.background = rc;
  setText('rv-val', r.rvol == null ? DASH : r.rvol.toFixed(2) + 'x'); $('rv-val').style.color = rc;
  $('lod-fill').style.width = clamp(r.lod_pct || 0, 0, 100) + '%'; setText('lod-val', pct(r.lod_pct));
  loadBars(r);
}

// ---------- chart ----------
const FRAMES = { D: { t: 'Daily', show: 126, step: 16 }, W: { t: 'Weekly', show: 1e9, step: 16 }, M: { t: 'Monthly', show: 1e9, step: 26 } };
const C = { tf: 'D', src: null, key: '', sym: '', bars: [], ma: [], maName: '', prev: null, hover: null, geo: null, status: 'loading', err: '', seq: 0, timer: 0 };
const cache = new Map();

function loadBars(r) {
  const key = [r.symbol, S.data.date, S.data.asof].join('|');
  if (C.prev !== r.prev_high) { C.prev = r.prev_high; if (key === C.key) drawChart(); }
  if (key === C.key) return;
  const same = C.sym === r.symbol + '|' + S.data.date;
  C.key = key; C.sym = r.symbol + '|' + S.data.date;
  C.seq++; clearTimeout(C.timer);
  if (cache.has(key)) return setBars(cache.get(key));
  if (!same || C.status !== 'ok') { C.bars = []; C.ma = []; C.hover = null; C.status = 'loading'; drawChart(); }
  C.timer = setTimeout(fetchBars, same ? 0 : 140, r.symbol, str(S.data.date), key, C.seq);   // waits while arrowing through rows
}
async function fetchBars(sym, date, key, seq) {
  try {
    const j = await getBars(sym, date);
    if (!Array.isArray(j.bars)) throw new Error('no bars in the answer');
    const ma = Array.isArray(j.ma) ? j.ma : [], o = { bars: [], ma: [], maName: str(j.ma_name) || 'Average' };
    j.bars.forEach((b, i) => {
      if (Array.isArray(b) && [1, 2, 3, 4].every(k => num(b[k]) != null)) { o.bars.push([str(b[0]), b[1], b[2], b[3], b[4], num(b[5])]); o.ma.push(num(ma[i])); }
    });
    cache.set(key, o);
    if (cache.size > 60) cache.delete(cache.keys().next().value);
    if (seq === C.seq) setBars(o);
  } catch (e) {
    if (seq !== C.seq) return;
    if (C.bars.length) C.key = '';          // keep the older chart, try again with the next update
    else { C.status = 'error'; C.err = e.message; drawChart(); }
  }
}
function setBars(o) { C.src = o; Object.assign(C, frame(o, C.tf)); C.status = C.bars.length ? 'ok' : 'empty'; C.hover = null; drawChart(); }

// Weekly and monthly candles are built from the daily bars, so the last one is still forming until its week or month ends.
function periodStart(d, tf) {
  if (tf === 'M') return d.slice(0, 7) + '-01';
  const t = new Date(d + 'T00:00:00Z'); t.setUTCDate(t.getUTCDate() - (t.getUTCDay() + 6) % 7);
  return t.toISOString().slice(0, 10);      // Monday
}
function frame(o, tf) {
  if (tf === 'D' || !o.bars.length) return o;
  const bars = [];
  for (const [d, op, h, l, c, v] of o.bars) {
    const p = periodStart(d, tf), b = bars[bars.length - 1];
    if (!b || b[0] !== p) bars.push([p, op, h, l, c, v]);
    else { b[2] = Math.max(b[2], h); b[3] = Math.min(b[3], l); b[4] = c; if (v != null) b[5] = (b[5] || 0) + v; }
  }
  // The stored history starts about two years back, usually part-way through a period. Newer listings keep their first candle.
  const age = (Date.parse(o.bars[o.bars.length - 1][0]) - Date.parse(o.bars[0][0])) / 864e5;
  if (age > 690 && bars.length > 1) bars.shift();
  let e = null;
  const ma = bars.map((b, i) => { e = e == null ? b[4] : e + (b[4] - e) * .2; return i < 8 ? null : e; });   // 9 EMA, blank until it has 9 candles
  return { bars, ma, maName: '9 EMA' };
}
function when(d) {
  if (C.tf === 'W') return 'Week of ' + day(d);
  return C.tf === 'M' ? new Date(d + 'T00:00:00Z').toLocaleString('en-US', { timeZone: 'UTC', month: 'short', year: 'numeric' }) : day(d);
}
const prevLabel = () => C.tf === 'D' ? 'Prev high' : 'Prev day high';

function fit(cv) {
  const w = cv.clientWidth, h = cv.clientHeight, k = window.devicePixelRatio || 1;
  if (cv.width !== Math.round(w * k) || cv.height !== Math.round(h * k)) { cv.width = Math.round(w * k); cv.height = Math.round(h * k); }
  const x = cv.getContext('2d'); x.setTransform(k, 0, 0, k, 0, 0); x.clearRect(0, 0, w, h);
  x.font = '11px Inter, system-ui, sans-serif'; x.textBaseline = 'middle';
  return [x, w, h];
}
function niceStep(span, n) { const s = span / n, p = 10 ** Math.floor(Math.log10(s)), m = s / p; return (m < 1.5 ? 1 : m < 3 ? 2 : m < 7 ? 5 : 10) * p; }
const crisp = v => Math.round(v) + .5;

function drawChart() {
  const [x, w, h] = fit($('cv'));
  fit($('cv2'));
  C.geo = null;
  $('chart-state').hidden = C.status === 'ok'; $('chart-retry').hidden = C.status !== 'error';
  setText('chart-text', C.status === 'loading' ? 'Loading chart' : C.status === 'error' ? `Could not load the chart: ${C.err}.` : C.status === 'empty' ? 'No daily bars for this stock.' : '');
  if (C.status !== 'ok' || !w) { $('ohlc').replaceChildren(); return; }
  const from = Math.max(0, C.bars.length - FRAMES[C.tf].show), B = C.bars.slice(from), M = C.ma.slice(from), n = B.length;
  const R = 62, W = w - R, top = 8, axis = 20, vh = Math.round((h - axis) * .16), ph = h - axis - vh - top - 10;
  let lo = Infinity, hi = -Infinity, vm = 0;
  B.forEach((b, i) => { lo = Math.min(lo, b[3]); hi = Math.max(hi, b[2]); vm = Math.max(vm, b[5] || 0); if (M[i] != null) { lo = Math.min(lo, M[i]); hi = Math.max(hi, M[i]); } });
  if (C.prev != null) { lo = Math.min(lo, C.prev); hi = Math.max(hi, C.prev); }
  const pad = (hi - lo) * .05 || hi * .01 || 1; lo -= pad; hi += pad;
  const step = Math.min(W / n, FRAMES[C.tf].step), X = i => W - (n - i - .5) * step, Y = v => top + (hi - v) / (hi - lo) * ph, vb = h - axis;
  // grid and axes
  x.strokeStyle = '#141c2a'; x.fillStyle = '#8b97a9'; x.lineWidth = 1; x.beginPath();
  const st = niceStep(hi - lo, 6), dp = Math.max(2, Math.min(4, -Math.floor(Math.log10(st))));
  for (let v = Math.ceil(lo / st) * st; v < hi; v += st) { const y = crisp(Y(v)); x.moveTo(0, y); x.lineTo(W, y); x.fillText(v.toFixed(dp), W + 8, y); }
  x.textAlign = 'center';
  let lastX = -99, pm = '';
  B.forEach((b, i) => {
    const m = b[0].slice(0, 7); if (m === pm) return; const first = pm === ''; pm = m;
    if (first && n > 30) return;
    if (C.tf !== 'D' && (m.slice(5) - 1) % 3) return;      // quarters only
    const px = X(i); if (px - lastX < 46 || px > W - 14 || px < 14) return; lastX = px;
    x.moveTo(crisp(px), 0); x.lineTo(crisp(px), vb);
    const t = new Date(b[0] + 'T00:00:00Z');
    x.fillText(isNaN(t) ? b[0] : t.toLocaleString('en-US', { timeZone: 'UTC', month: 'short' }) + (t.getUTCMonth() ? '' : ' ' + t.getUTCFullYear()), px, h - axis / 2);
  });
  x.stroke(); x.textAlign = 'left';
  // volume and candles, one path per colour
  const bw = Math.max(1, Math.min(11, step * .68));
  for (const up of [true, false]) {
    const col = up ? '#089981' : '#f23645';
    x.fillStyle = col; x.globalAlpha = .38; x.beginPath();
    B.forEach((b, i) => { if ((b[4] >= b[1]) === up && b[5] && vm) { const y = b[5] / vm * vh; x.rect(X(i) - bw / 2, vb - y, bw, y); } });
    x.fill(); x.globalAlpha = 1; x.beginPath();
    B.forEach((b, i) => {
      if ((b[4] >= b[1]) !== up) return;
      const c = X(i), y1 = Y(Math.max(b[1], b[4])), y2 = Y(Math.min(b[1], b[4]));
      x.rect(c - .5, Y(b[2]), 1, Math.max(1, Y(b[3]) - Y(b[2]))); x.rect(c - bw / 2, y1, bw, Math.max(1, y2 - y1));
    });
    x.fill();
  }
  x.strokeStyle = '#4f8fc9'; x.lineWidth = 1.5; x.beginPath();
  let pen = false; M.forEach((v, i) => { if (v == null) { pen = false; return; } pen ? x.lineTo(X(i), Y(v)) : x.moveTo(X(i), Y(v)); pen = true; }); x.stroke();
  x.lineWidth = 1;
  const last = B[n - 1], tags = [{ v: last[4], bg: last[4] >= last[1] ? '#07806c' : '#c92a38', fg: '#fff' }];
  const dash = (v, c, d) => { x.strokeStyle = c; x.setLineDash(d); x.beginPath(); x.moveTo(0, crisp(Y(v))); x.lineTo(W, crisp(Y(v))); x.stroke(); x.setLineDash([]); };
  dash(last[4], last[4] >= last[1] ? '#08998190' : '#f2364590', [1, 3]);
  if (M[n - 1] != null) tags.push({ v: M[n - 1], bg: '#2f6da6', fg: '#fff' });
  if (C.prev != null) {
    dash(C.prev, '#c9a25b', [6, 4]); tags.push({ v: C.prev, bg: '#c9a25b', fg: '#141005' });
    x.fillStyle = '#c9a25b'; x.fillText(prevLabel(), 6, Y(C.prev) < 20 ? Y(C.prev) + 9 : Y(C.prev) - 8);
  }
  // price labels, pushed apart so none cover each other
  tags.forEach(t => t.y = Y(t.v)); tags.sort((a, b) => a.y - b.y);
  for (let i = 1; i < tags.length; i++) tags[i].y = Math.max(tags[i].y, tags[i - 1].y + 17);
  const over = tags[tags.length - 1].y - (vb - 9); if (over > 0) tags.forEach(t => t.y -= over);
  for (const t of tags) { x.fillStyle = t.bg; x.fillRect(W + 2, t.y - 8, R - 2, 16); x.fillStyle = t.fg; x.fillText(price(t.v), W + 8, t.y + .5); }
  C.geo = { from, n, W, X, Y, step, vb, top, ph, hi, lo, R, h, w };
  if (C.hover != null && C.hover < from) C.hover = null;
  drawCross();
}
let crossY = null;
function drawCross() {
  const g = C.geo; if (!g) return;
  const i = C.hover ?? C.bars.length - 1, b = C.bars[i], pb = C.bars[i - 1], [x] = fit($('cv2'));
  if (C.hover != null) {
    const px = crisp(g.X(i - g.from));
    x.strokeStyle = '#8b97a9'; x.setLineDash([3, 3]); x.beginPath(); x.moveTo(px, 0); x.lineTo(px, g.vb);
    if (crossY != null && crossY < g.top + g.ph) { x.moveTo(0, crisp(crossY)); x.lineTo(g.W, crisp(crossY)); }
    x.stroke(); x.setLineDash([]);
    x.fillStyle = '#2b374b'; const tw = 78, tx = clamp(px - tw / 2, 0, g.W - tw);
    x.fillRect(tx, g.vb + 1, tw, 18);
    if (crossY != null && crossY < g.top + g.ph) x.fillRect(g.W + 2, crossY - 8, g.R - 2, 16);
    x.fillStyle = '#fff'; x.textAlign = 'center'; x.fillText(C.tf === 'M' ? when(b[0]) : day(b[0]), tx + tw / 2, g.vb + 10); x.textAlign = 'left';
    if (crossY != null && crossY < g.top + g.ph) x.fillText(price(g.hi - (crossY - g.top) / g.ph * (g.hi - g.lo)), g.W + 8, crossY + .5);
  }
  const cls = b[4] >= b[1] ? 'up' : 'dn', out = [el('span', 'dim', when(b[0]))];
  [['O', 1], ['H', 2], ['L', 3], ['C', 4]].forEach(([t, k]) => { const s = el('span', '', t + ' '); s.append(el('span', cls, price(b[k]))); out.push(s); });
  if (pb) { const ch = b[4] - pb[4]; out.push(el('span', ch >= 0 ? 'up' : 'dn', signed(pb[4] ? ch / pb[4] * 100 : null))); }
  out.push(el('span', 'dim', 'Vol ' + vol(b[5])), el('span', 'ma', `${C.maName} ${C.ma[i] == null ? '–' : price(C.ma[i])}`));
  if (C.prev != null) out.push(el('span', 'ph', prevLabel() + ' ' + price(C.prev)));
  $('ohlc').replaceChildren(...out);
}
{
  const cw = $('chart-wrap'); let q = 0, ev = null;
  const at = e => {
    ev = e; if (q) return;
    q = requestAnimationFrame(() => {
      q = 0; const g = C.geo; if (!g || !ev) return;
      const r = cw.getBoundingClientRect(), px = ev.clientX - r.left;
      if (px > g.W) { C.hover = null; return drawCross(); }
      crossY = ev.clientY - r.top;
      C.hover = g.from + clamp(Math.round(g.n - .5 - (g.W - px) / g.step), 0, g.n - 1); drawCross();
    });
  };
  cw.addEventListener('pointermove', at); cw.addEventListener('pointerdown', at);
  const off = () => { ev = null; C.hover = null; drawCross(); };
  cw.addEventListener('pointerleave', e => { if (e.pointerType === 'mouse') off(); });
  cw.addEventListener('blur', off);
  cw.addEventListener('keydown', e => {
    const s = { ArrowLeft: -1, ArrowRight: 1 }[e.key], g = C.geo; if (!s || !g) return;
    e.preventDefault(); crossY = null;
    C.hover = clamp((C.hover ?? C.bars.length) + s, g.from, C.bars.length - 1); drawCross();
  });
}
for (const [k, f] of Object.entries(FRAMES)) {
  const b = el('button', '', f.t); b.type = 'button'; b.setAttribute('aria-pressed', k === C.tf);
  b.onclick = () => { C.tf = k; for (const o of $('ranges').children) o.setAttribute('aria-pressed', o === b); if (C.src && C.status === 'ok') setBars(C.src); };
  $('ranges').append(b);
}
$('chart-retry').onclick = () => { C.key = ''; renderDetail(); };

// ---------- signal map: progress against RVOL, coloured by grade ----------
let pts = [], hot = null;
function drawMap() {
  if ($('map').hidden) return;
  const [x, w, h] = fit($('map-cv')); if (!w) return;
  const L = 42, T = 14, W = w - L - 14, H = h - T - 40;
  const X = v => L + Math.sqrt(clamp(v, 0, RVOL_MAX) / RVOL_MAX) * W, Y = v => T + (100 - clamp(v, 0, 100)) / 100 * H;
  x.fillStyle = '#0c1a18'; x.fillRect(X(RVOL_TICK), T - 6, L + W - X(RVOL_TICK) + 8, Y(80) - T + 6);
  x.strokeStyle = '#141c2a'; x.fillStyle = '#8b97a9'; x.beginPath(); x.textAlign = 'right';
  for (let v = 0; v <= 100; v += 20) { x.moveTo(L, crisp(Y(v))); x.lineTo(L + W, crisp(Y(v))); x.fillText(v + '%', L - 8, Y(v)); }
  x.textAlign = 'center';
  for (const v of [0, .1, .25, .5, 1, 1.5, 2, 3]) { x.moveTo(crisp(X(v)), T); x.lineTo(crisp(X(v)), T + H); x.fillText(v === 3 ? '3x+' : v + 'x', X(v), T + H + 13); }
  x.stroke();
  x.fillText('RVOL (square-root scale)', L + W / 2, T + H + 30);
  x.strokeStyle = '#ffffff80'; x.setLineDash([4, 4]); x.beginPath(); x.moveTo(crisp(X(RVOL_TICK)), T - 6); x.lineTo(crisp(X(RVOL_TICK)), T + H); x.stroke(); x.setLineDash([]);
  x.textAlign = 'left'; x.fillText('Trigger progress', L + 4, 7);
  const ok = S.view.filter(r => r.progress != null && r.rvol != null);
  pts = ok.map(r => ({ r, x: X(r.rvol), y: Y(r.progress) }));
  const rad = pts.length > 400 ? 3.5 : 5;
  for (const p of [...pts].reverse()) {
    x.beginPath(); x.arc(p.x, p.y, rad, 0, 7);
    const c = gradeColor(p.r.grade);
    if (c) { x.fillStyle = c; x.fill(); x.strokeStyle = '#060a13'; } else x.strokeStyle = '#8b97a9';
    x.stroke();
  }
  // names for the selected stock and the furthest along, where there is room
  const boxes = [], sel = pts.find(p => p.r.symbol === S.sel);
  const top = [...pts].filter(p => p.r.progress >= 70).sort((a, b) => b.r.progress - a.r.progress || b.r.rvol - a.r.rvol).slice(0, 40);
  x.textAlign = 'left';
  for (const p of [sel, ...top]) {
    if (!p) continue;
    const t = p.r.symbol.slice(0, 12), tw = x.measureText(t).width;
    let bx = p.x + rad + 4; if (bx + tw > w) bx = p.x - rad - 4 - tw;
    const b = [bx, p.y - 7, bx + tw, p.y + 7];
    if (p !== sel && (boxes.some(o => b[0] < o[2] && b[2] > o[0] && b[1] < o[3] && b[3] > o[1]) || pts.some(o => o !== p && o.x > b[0] - 3 && o.x < b[2] + 3 && Math.abs(o.y - p.y) < 9))) continue;
    boxes.push(b);
    if (p === sel) { x.fillStyle = '#060a13d0'; x.fillRect(b[0] - 2, b[1], tw + 4, 14); }
    x.fillStyle = p === sel ? '#fff' : '#b6c0cf'; x.fillText(t, bx, p.y);
  }
  for (const [p, c] of [[sel, '#c9a25b'], [hot, '#fff']]) if (p) { x.strokeStyle = c; x.lineWidth = 2; x.beginPath(); x.arc(p.x, p.y, rad + 3, 0, 7); x.stroke(); x.lineWidth = 1; }
  const miss = S.view.length - ok.length;
  setText('mapinfo', `${ok.length} plotted: ${FILTER}` + (miss ? `, ${miss} without progress or RVOL` : ''));
  $('map-cv').setAttribute('aria-label', `Scatter of trigger progress against RVOL for ${ok.length} stocks. The same values are in the All and Setups tables.`);
}
function nearest(e) {
  const r = $('map-cv').getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top;
  let best = null, bd = 18 * 18;
  for (const p of pts) { const d = (p.x - mx) ** 2 + (p.y - my) ** 2; if (d < bd) { bd = d; best = p; } }
  return best;
}
function mapHover(p) {
  if (p === hot) return;
  hot = p; drawMap();
  const t = $('map-tip'); t.hidden = !p; if (!p) return;
  const r = p.r;
  t.textContent = `${r.symbol}\nProgress ${pct(r.progress)}   RVOL ${r.rvol.toFixed(2)}x\nGrade ${pct(r.grade)}\n${r.waiting ? 'Waiting on: ' + r.waiting : 'All triggers met'}`;
  const W = $('map-wrap');
  t.style.left = clamp(p.x + 12, 0, Math.max(0, W.clientWidth - t.offsetWidth)) + 'px';
  t.style.top = (p.y + 14 + t.offsetHeight > W.clientHeight ? p.y - 14 - t.offsetHeight : p.y + 14) + 'px';
}
$('map-cv').addEventListener('pointermove', e => mapHover(nearest(e)));
$('map-cv').addEventListener('pointerleave', () => mapHover(null));
$('map-cv').addEventListener('click', e => { const p = nearest(e); if (p) { select(p.r.symbol); reveal(); } });

// ---------- controls ----------
const stacked = matchMedia('(max-width:900px)');
const reveal = () => { if (stacked.matches) $('detail').scrollIntoView({ block: 'start' }); };
$('back').onclick = () => { scrollTo(0, 0); $('grid').focus({ preventScroll: true }); };
$('tbody').addEventListener('click', e => {
  const tr = e.target.closest('tr.r'); if (!tr) return;
  $('grid').focus({ preventScroll: true });
  select(S.view[+tr.dataset.i].symbol); reveal();
});
$('thead').addEventListener('click', e => {
  const b = e.target.closest('[data-sort]'); if (!b) return;
  const k = b.dataset.sort, cur = S.sort.find(s => s.k === k), first = isText(k) ? 1 : -1;
  if (e.shiftKey) { if (cur) cur.d *= -1; else S.sort.push({ k, d: first }); }
  else S.sort = [{ k, d: cur && S.sort[0] === cur ? -cur.d : first }];
  computeView(); renderHead(); $('grid').scrollTop = 0; renderTable(true);
});
document.querySelectorAll('[data-tab]').forEach(b => b.onclick = () => { if (S.tab === b.dataset.tab) return; S.tab = b.dataset.tab; mapHover(null); $('grid').scrollTop = 0; update(); });
document.querySelectorAll('[data-scope]').forEach(b => b.onclick = () => { S.scope = b.dataset.scope; mapHover(null); update(); });
$('date').onchange = e => { const v = e.target.value, newest = (S.data.dates || [])[0]; $('grid').scrollTop = 0; load(v === newest ? null : v); };
$('refresh').onclick = refresh;
$('retry').onclick = () => load(S.failedDate ?? null);
$('state-btn').onclick = () => stateAct && stateAct();
$('search').oninput = e => { S.q = e.target.value.trim().toLowerCase(); $('grid').scrollTop = 0; computeView(); renderTabs(); renderList(); renderDetail(); };

let toastT = 0;
function toast(t) { const e = $('toast'); e.textContent = t; e.classList.add('on'); clearTimeout(toastT); toastT = setTimeout(() => e.classList.remove('on'), 2200); }
$('copy').onclick = async () => {
  const t = S.view.map(r => r.symbol).join(','), n = S.view.length;
  let ok = false;
  try { await navigator.clipboard.writeText(t); ok = true; } catch {
    const a = el('textarea'); a.value = t; document.body.append(a); a.select();
    try { ok = document.execCommand('copy'); } catch { /* reported below */ }
    a.remove();
  }
  toast(ok ? `Copied ${n} ticker${n === 1 ? '' : 's'}` : 'The browser blocked copying');
};

for (const c of COLS) {
  if (c.fixed) continue;
  const l = el('label'), i = el('input'); i.type = 'checkbox'; i.checked = shown.has(c.k);
  i.onchange = () => {
    if (i.checked) shown.add(c.k); else shown.delete(c.k);
    try { localStorage.setItem('screener.cols', JSON.stringify([...shown])); } catch { /* not saved */ }
    renderHead(); renderTable(true);
  };
  l.append(i, c.n); $('cols-pop').append(l);
}
const cols = open => { $('cols-pop').hidden = !open; $('cols-btn').setAttribute('aria-expanded', open); };
$('cols-btn').onclick = () => cols($('cols-pop').hidden);
document.addEventListener('pointerdown', e => { if (!e.target.closest('.cols')) cols(false); });

document.addEventListener('keydown', e => {
  if (e.altKey || e.ctrlKey || e.metaKey) return;
  const a = document.activeElement, tag = a ? a.tagName : '', search = a === $('search');
  if (e.key === 'Escape') { if (!$('cols-pop').hidden) { cols(false); $('cols-btn').focus(); } return; }
  if (e.key === '/' && !search && tag !== 'SELECT') { e.preventDefault(); $('search').focus(); return; }
  if (e.key === 'Enter' && search && S.view.length) { select(S.view[0].symbol, true); return; }
  if ((tag === 'INPUT' && !search) || tag === 'SELECT' || (a && $('detail').contains(a))) return;
  const page = Math.max(1, Math.floor($('grid').clientHeight / ROW_H) - 2), grid = a === $('grid');
  const step = { ArrowDown: 1, ArrowUp: -1, ...(grid ? { PageDown: page, PageUp: -page, Home: -1e9, End: 1e9 } : {}) }[e.key];
  if (step) { e.preventDefault(); move(step); }
});

let rz = 0;
new ResizeObserver(() => { cancelAnimationFrame(rz); rz = requestAnimationFrame(() => { drawChart(); if (S.tab === 'map') drawMap(); else renderTable(); }); }).observe($('main'));

renderHead(); renderTabs(); load();
