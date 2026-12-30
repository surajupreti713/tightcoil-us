(function () {
  "use strict";

  const THEME_STORAGE_KEY = "tightcoil-us-theme";
  const POS_STORAGE_KEY = "tightcoil-us-pos-helper";
  const NOTIFY_STORAGE_KEY = "tightcoil-us-notify";
  const SEEN_BK_KEY = "tightcoil-us-seen-breakouts";
  const SEEN_TRADE_KEY = "tightcoil-us-seen-trade-events";
  const LAST_GOOD_KEY = "tightcoil-us-last-good-time";
  const STARRED_STORAGE_KEY = "tightcoil-us-starred";

  const HEADER_TERMS = new Set(["CoilW%", "DryVol", "RVol", "Conf", "Dist%", "Ready", "Risk%", "RSI(14)", "RS SPY", "2R Target", "Sector", "52W High%"]);
  // GitHub Actions scan slots in US/Eastern (see .github/workflows/update-site.yml): hourly at :30,
  // 10:30 .. 16:30, right after each 1h bar closes (the 16:30 run covers the close).
  const CI_SCAN_SLOTS_ET = [[10, 30], [11, 30], [12, 30], [13, 30], [14, 30], [15, 30], [16, 30]];

  const state = {
    summary: null,
    tf: "1d",
    univ: "ALL",
    tightOnly: false,
    dryVolOnly: false,
    weeklyOptsOnly: true,
    starredOnly: false,
    sectorFilter: "ALL",
    bestSetups: false,
    starred: new Set(),
    activeTableKey: "breakouts",
    search: "",
    selectedSymbol: null,
    chartTf: "1d",
    chartDataCache: new Map(),
    tvChart: null,
    resizeObserver: null,
    theme: "dark",
    sort: {},
    renderedRows: { breakouts: [], watchlist: [], near_misses: [], signals: [], forward: [] },
    forwardTf: "ALL",
    tradeStatus: "ALL",
    breakdownDim: "timeframe",
    curveTf: "ALL",
    positions: [],
    notifyEnabled: false,
    lastFocusedEl: null,
  };

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function safeFilename(sym) {
    return String(sym || "").replace(/[^A-Za-z0-9._-]+/g, "_");
  }

  function fmtNum(v, digits = 2) {
    if (v == null || v === "") return "-";
    const n = Number(v);
    return Number.isFinite(n) ? n.toFixed(digits) : "-";
  }

  function announce(msg) {
    const el = document.getElementById("liveRegion");
    if (!el) return;
    el.textContent = "";
    setTimeout(() => {
      el.textContent = msg;
    }, 20);
  }

  function humanRule(name) {
    const s = String(name || "").replace(/_/g, " ").trim();
    return s ? s.charAt(0).toUpperCase() + s.slice(1) : "";
  }

  function fmtSignalTime(ts) {
    const m = String(ts || "").match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/);
    if (!m) return String(ts || "");
    const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    const day = `${Number(m[3])} ${months[Number(m[2]) - 1]}`;
    const hhmm = `${m[4]}:${m[5]}`;
    return hhmm === "00:00" ? day : `${day}, ${hhmm}`;
  }

  // ---- US/Eastern Clock, NYSE Calendar & Market Hours (Browser-Computed, DST-aware) ----
  const ET_PARTS_FMT = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    weekday: "short",
  });
  const WEEKDAYS = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 };

  function ymd(y, m, d) {
    return `${y}-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
  }
  function nthWeekday(y, m, wd, n) {
    // m is 1-based; n=-1 => last
    if (n > 0) {
      const first = new Date(Date.UTC(y, m - 1, 1)).getUTCDay();
      return 1 + ((wd - first + 7) % 7) + 7 * (n - 1);
    }
    const lastDay = new Date(Date.UTC(y, m, 0)).getUTCDate();
    const lastWd = new Date(Date.UTC(y, m - 1, lastDay)).getUTCDay();
    return lastDay - ((lastWd - wd + 7) % 7);
  }
  function observed(y, m, d) {
    const wd = new Date(Date.UTC(y, m - 1, d)).getUTCDay();
    const shift = wd === 6 ? -1 : wd === 0 ? 1 : 0;
    const o = new Date(Date.UTC(y, m - 1, d + shift));
    return ymd(o.getUTCFullYear(), o.getUTCMonth() + 1, o.getUTCDate());
  }
  function easter(y) {
    const a = y % 19, b = Math.floor(y / 100), c = y % 100, d = Math.floor(b / 4), e = b % 4;
    const f = Math.floor((b + 8) / 25), g = Math.floor((b - f + 1) / 3), h = (19 * a + b - d - g + 15) % 30;
    const i = Math.floor(c / 4), k = c % 4, l = (32 + 2 * e + 2 * i - h - k) % 7, mm = Math.floor((a + 11 * h + 22 * l) / 451);
    const month = Math.floor((h + l - 7 * mm + 114) / 31), day = ((h + l - 7 * mm + 114) % 31) + 1;
    return new Date(Date.UTC(y, month - 1, day));
  }
  const nyseCalCache = new Map();
  function nyseCalendar(y) {
    if (nyseCalCache.has(y)) return nyseCalCache.get(y);
    const hol = new Set();
    const ny = new Date(Date.UTC(y, 0, 1)).getUTCDay();
    if (ny === 0) hol.add(ymd(y, 1, 2));
    else if (ny !== 6) hol.add(ymd(y, 1, 1));
    hol.add(ymd(y, 1, nthWeekday(y, 1, 1, 3)));
    hol.add(ymd(y, 2, nthWeekday(y, 2, 1, 3)));
    const gf = new Date(easter(y).getTime() - 2 * 86400000);
    hol.add(ymd(gf.getUTCFullYear(), gf.getUTCMonth() + 1, gf.getUTCDate()));
    hol.add(ymd(y, 5, nthWeekday(y, 5, 1, -1)));
    if (y >= 2022) hol.add(observed(y, 6, 19));
    hol.add(observed(y, 7, 4));
    hol.add(ymd(y, 9, nthWeekday(y, 9, 1, 1)));
    const tg = nthWeekday(y, 11, 4, 4);
    hol.add(ymd(y, 11, tg));
    hol.add(observed(y, 12, 25));
    const early = new Set();
    const jul3wd = new Date(Date.UTC(y, 6, 3)).getUTCDay();
    if (jul3wd >= 1 && jul3wd <= 4 && !hol.has(ymd(y, 7, 3))) early.add(ymd(y, 7, 3));
    early.add(ymd(y, 11, tg + 1));
    const xeWd = new Date(Date.UTC(y, 11, 24)).getUTCDay();
    if (xeWd >= 1 && xeWd <= 5 && !hol.has(ymd(y, 12, 24))) early.add(ymd(y, 12, 24));
    const cal = { hol, early };
    nyseCalCache.set(y, cal);
    return cal;
  }

  function getEtClock(nowDate) {
    const d = nowDate || new Date();
    const parts = {};
    for (const p of ET_PARTS_FMT.formatToParts(d)) parts[p.type] = p.value;
    const year = Number(parts.year);
    const month = Number(parts.month);
    const day = Number(parts.day);
    const hour = Number(parts.hour) % 24;
    const minute = Number(parts.minute);
    const weekday = WEEKDAYS[parts.weekday] ?? 0; // 0=Sun .. 6=Sat
    const totalMin = hour * 60 + minute;
    const dateKey = ymd(year, month, day);
    const cal = nyseCalendar(year);
    const isWeekday = weekday >= 1 && weekday <= 5;
    const isEarlyClose = cal.early.has(dateKey);
    const closeMin = isEarlyClose ? 13 * 60 : 16 * 60;
    const inHours = totalMin >= 9 * 60 + 30 && totalMin <= closeMin;
    const isHoliday = (isWeekday && cal.hol.has(dateKey)) || Boolean(state.summary && state.summary.is_holiday && isWeekday);
    const marketOpen = isWeekday && inHours && !isHoliday;
    return { weekday, hour, minute, totalMin, isWeekday, inHours, isHoliday, isEarlyClose, marketOpen };
  }

  function nextScanHint() {
    const clk = getEtClock();
    if (!clk.isWeekday || clk.isHoliday) return "next session 10:30 ET";
    for (const [h, m] of CI_SCAN_SLOTS_ET) {
      if (h * 60 + m > clk.totalMin) {
        return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")} ET`;
      }
    }
    return "next session 10:30 ET";
  }

  function getFreshnessInfo() {
    const s = state.summary;
    const clk = getEtClock();
    if (!s) return { cls: "pill-muted", text: "Loading..." };
    const rawIso = s.generated_at_utc || s.generated_iso;
    let ageMin = null;
    if (rawIso) {
      const parsed = Date.parse(rawIso);
      if (Number.isFinite(parsed)) {
        ageMin = Math.max(0, Math.round((Date.now() - parsed) / 60000));
      }
    }
    let cls = "pill-muted";
    let note = "";
    // Scans run hourly (first one ~10:30 ET), so only flag staleness after the first scan of the day
    // and allow for GitHub's scheduling delays.
    if (ageMin != null && clk.marketOpen && clk.totalMin >= 11 * 60) {
      if (ageMin > 180) {
        cls = "pill-stale-danger";
        note = ` (${Math.floor(ageMin / 60)}h+ old)`;
      } else if (ageMin > 90) {
        cls = "pill-stale-warn";
        note = ` (${ageMin}m old)`;
      }
    }
    return { cls, text: `Updated: ${s.generated_at_et || "-"}${note}` };
  }

  // ---- Theme ----
  function readSavedTheme() {
    try {
      const saved = localStorage.getItem(THEME_STORAGE_KEY);
      if (saved === "light" || saved === "dark") return saved;
    } catch (e) {}
    return "dark";
  }

  function saveTheme(theme) {
    try {
      localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch (e) {}
  }

  function applyTheme(theme, rerenderChart) {
    state.theme = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", state.theme);
    saveTheme(state.theme);

    const icon = document.getElementById("themeIcon");
    const mobBtn = document.getElementById("themeToggleMob");
    const label = document.getElementById("themeLabel");
    const sym = state.theme === "dark" ? "&#9788;" : "&#9790;";
    if (icon) icon.innerHTML = sym;
    if (mobBtn) mobBtn.innerHTML = sym;
    if (label) label.textContent = state.theme === "dark" ? "Light" : "Dark";

    renderChartLegend();
    if (rerenderChart && state.selectedSymbol) {
      const payload = state.chartDataCache.get(state.selectedSymbol);
      if (payload) renderChart(payload);
    }
  }

  function getChartPalette() {
    if (state.theme === "light") {
      return {
        bg: "#ffffff",
        text: "#333330",
        grid: "rgba(17, 17, 17, 0.08)",
        border: "#111111",
        up: "#15803d",
        down: "#b91c1c",
        upVol: "rgba(21, 128, 61, 0.28)",
        downVol: "rgba(185, 28, 28, 0.28)",
        trigger: "#c98a00",
        stop: "#b91c1c",
        coil: "#9a6700",
        ema9: "#15803d",
        ema21: "#c98a00",
        ema50: "#1d4ed8",
        ema200: "#7e22ce",
        pivotR2: "#b91c1c",
        pivotR1: "#dc2626",
        pivotP: "#5f5b52",
        pivotS1: "#16a34a",
        pivotS2: "#15803d",
      };
    }
    return {
      bg: "#171716",
      text: "#d8d3c8",
      grid: "rgba(244, 240, 232, 0.07)",
      border: "#3e3d37",
      up: "#b8f34a",
      down: "#ff6b5e",
      upVol: "rgba(184, 243, 74, 0.28)",
      downVol: "rgba(255, 107, 94, 0.28)",
      trigger: "#ffd84d",
      stop: "#ff6b5e",
      coil: "#ffd84d",
      ema9: "#b8f34a",
      ema21: "#ffd84d",
      ema50: "#7fd8ff",
      ema200: "#a78bfa",
      pivotR2: "#ff6b5e",
      pivotR1: "#fca5a5",
      pivotP: "#9f9a8e",
      pivotS1: "#86efac",
      pivotS2: "#b8f34a",
    };
  }

  function renderChartLegend() {
    const el = document.getElementById("chartLegend");
    if (!el) return;
    const pal = getChartPalette();
    const showEmas = Boolean(document.getElementById("showEmas")?.checked);
    const showLevels = Boolean(document.getElementById("showLevels")?.checked);
    const showTargets = Boolean(document.getElementById("showTargets")?.checked);
    const showCoil = Boolean(document.getElementById("showCoil")?.checked);
    const showPivots = Boolean(document.getElementById("showPivots")?.checked);
    const showRsi = Boolean(document.getElementById("showRsi")?.checked);

    const swatches = [
      ["showEmas", "EMA 9", pal.ema9, showEmas],
      ["showEmas", "EMA 21", pal.ema21, showEmas],
      ["showEmas", "EMA 50", pal.ema50, showEmas],
      ["showEmas", "EMA 200", pal.ema200, showEmas],
      ["showLevels", "Breakout", pal.trigger, showLevels],
      ["showLevels", "Stop", pal.stop, showLevels],
      ["showTargets", "2R / 3R Targets", pal.up, showTargets],
      ["showCoil", "Coil / Wedge", pal.coil, showCoil],
      ["showPivots", "Pivots", pal.pivotP, showPivots],
      ["showRsi", "RSI(14)", pal.ema200, showRsi],
    ];
    el.innerHTML = swatches
      .map(
        ([chkId, name, color, on]) =>
          `<button type="button" class="legend-swatch" data-toggle="${chkId}" aria-pressed="${on ? "true" : "false"}"><span class="swatch-dot" style="background:${color}"></span>${esc(name)}</button>`
      )
      .join("");

    el.querySelectorAll(".legend-swatch").forEach((btn) => {
      btn.addEventListener("click", () => {
        const chk = document.getElementById(btn.getAttribute("data-toggle"));
        if (!chk) return;
        chk.checked = !chk.checked;
        renderChartLegend();
        if (state.selectedSymbol) {
          const payload = state.chartDataCache.get(state.selectedSymbol);
          if (payload) renderChart(payload);
        }
      });
    });
  }

  // ---- Starred Watchlist & Sector Filtering ----
  function loadStarred() {
    try {
      const arr = JSON.parse(localStorage.getItem(STARRED_STORAGE_KEY) || "[]");
      if (Array.isArray(arr)) state.starred = new Set(arr.map((s) => String(s).toUpperCase()));
    } catch (e) {}
    updateStarBadge();
  }

  function saveStarred() {
    try {
      localStorage.setItem(STARRED_STORAGE_KEY, JSON.stringify(Array.from(state.starred)));
    } catch (e) {}
    updateStarBadge();
  }

  function updateStarBadge() {
    const el = document.getElementById("starredCountBadge");
    if (el) el.textContent = String(state.starred.size);
  }

  function toggleStar(sym) {
    const s = String(sym || "").toUpperCase();
    if (!s) return;
    if (state.starred.has(s)) state.starred.delete(s);
    else state.starred.add(s);
    saveStarred();
    renderTables();
  }

  function wireStarButtons(rootEl) {
    if (!rootEl) return;
    rootEl.querySelectorAll(".star-btn[data-star]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        toggleStar(btn.getAttribute("data-star"));
      });
    });
  }

  function renderSectorStrip() {
    const host = document.getElementById("sectorStrip");
    if (!host) return;
    const list = (state.summary && state.summary.sector_counts) || [];
    if (!list.length) {
      host.classList.add("hidden");
      host.innerHTML = "";
      return;
    }
    host.classList.remove("hidden");
    const pills = [
      `<button type="button" class="press sector-pill${state.sectorFilter === "ALL" ? " active" : ""}" data-sector="ALL">All Sectors</button>`,
      ...list.slice(0, 10).map(
        (item) =>
          `<button type="button" class="press sector-pill${state.sectorFilter === item.sector ? " active" : ""}" data-sector="${esc(item.sector)}">${esc(item.sector)} <span class="sec-cnt">${esc(item.count)}</span></button>`
      ),
    ];
    host.innerHTML = `<span class="label-mono">Sectors</span><div class="sector-pills">${pills.join("")}</div>`;
    host.querySelectorAll(".sector-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sec = btn.getAttribute("data-sector") || "ALL";
        state.sectorFilter = state.sectorFilter === sec && sec !== "ALL" ? "ALL" : sec;
        renderTables();
      });
    });
  }

  // ---- Filtering & Badges ----
  function universeMatch(rowUniv, filter) {
    if (filter === "ALL") return true;
    if (filter === "SP500") return rowUniv === "SP500" || rowUniv === "SP500+NDX";
    if (filter === "NDX") return rowUniv === "NDX" || rowUniv === "SP500+NDX";
    return rowUniv === filter;
  }

  // ---- Options filter (summary.options, from options_check.py) ----
  const OPTION_WORDS = {
    good: { label: "Wkly opts", cls: "opt-good", text: "Weekly options with an active chain" },
    thin: { label: "Thin opts", cls: "opt-thin", text: "Weekly options, but little open interest near the price" },
    monthly: { label: "Monthly opts", cls: "opt-thin", text: "Monthly options only, no weeklies" },
    none: { label: "No opts", cls: "opt-none", text: "No listed options" },
  };

  function optionsFor(sym) {
    const m = (state.summary && state.summary.options) || {};
    return m[String(sym || "").toUpperCase()] || null;
  }

  /** True when the stock should be listed under the "Weekly options" switch. Unrated stocks are kept. */
  function passesOptions(sym) {
    if (!state.weeklyOptsOnly) return true;
    const o = optionsFor(sym);
    if (!o) return !Object.keys((state.summary && state.summary.options) || {}).length; // no ratings at all: don't empty every list
    return o.rating === "good";
  }

  function optionsBadgeHtml(sym) {
    const o = optionsFor(sym);
    const w = o && OPTION_WORDS[o.rating];
    if (!w) return "";
    const detail = `${w.text}. ${o.expirations_28d ?? 0} expirations in the next 4 weeks, ${Number(o.open_interest || 0).toLocaleString()} contracts open near the price (checked ${o.checked || "?"}).`;
    return `<span class="opt-badge ${w.cls}" title="${esc(detail)}">${esc(w.label)}</span>`;
  }

  function filterRows(rows) {
    const q = state.search.trim().toUpperCase();
    return (rows || []).filter((r) => {
      if (!universeMatch(r.universe, state.univ)) return false;
      if (state.tightOnly && !r.is_tight_coil) return false;
      if (state.dryVolOnly && !r.coil_dry_vol) return false;
      if (!passesOptions(r.symbol)) return false;
      if (state.starredOnly && !state.starred.has(String(r.symbol).toUpperCase())) return false;
      if (state.sectorFilter !== "ALL" && (r.sector || "Other") !== state.sectorFilter) return false;
      if (q && !String(r.symbol).toUpperCase().includes(q)) return false;
      return true;
    });
  }

  function applyBestSetupsOrder(rows, isBreakout) {
    if (!state.bestSetups) return rows;
    return rows.slice().sort((a, b) => {
      const tDiff = (b.is_tight_coil ? 1 : 0) - (a.is_tight_coil ? 1 : 0);
      if (tDiff !== 0) return tDiff;
      const dVol = (b.coil_dry_vol ? 1 : 0) - (a.coil_dry_vol ? 1 : 0);
      if (dVol !== 0) return dVol;
      const rDiff = (Number(b.readiness_score) || 0) - (Number(a.readiness_score) || 0);
      if (rDiff !== 0) return rDiff;
      const cA = a.confluence && a.confluence !== "-" ? a.confluence.split("+").length : 0;
      const cB = b.confluence && b.confluence !== "-" ? b.confluence.split("+").length : 0;
      if (cB !== cA) return cB - cA;
      if (!isBreakout) {
        const distA = Number.isFinite(Number(a.dist_to_breakout_pct)) ? Number(a.dist_to_breakout_pct) : 99;
        const distB = Number.isFinite(Number(b.dist_to_breakout_pct)) ? Number(b.dist_to_breakout_pct) : 99;
        if (distA !== distB) return distA - distB;
      }
      return (Number(b.rs_spy_pct) || -999) - (Number(a.rs_spy_pct) || -999);
    });
  }

  function univBadge(u) {
    if (u === "NYSE") return '<span class="tag tag-nyse">NYSE</span>';
    if (u === "NASDAQ") return '<span class="tag tag-nasdaq">NQ</span>';
    if (u === "NDX") return '<span class="tag tag-ipo">NDX</span>';
    if (u === "SP500") return '<span class="tag tag-fno">S&amp;P</span>';
    if (u === "SP500+NDX") return '<span class="tag tag-fno">S&amp;P</span> <span class="tag tag-ipo">NDX</span>';
    return `<span class="tag tag-fno">${esc(u || "US")}</span>`;
  }

  function coilBadge(r) {
    return r.is_tight_coil
      ? '<span class="tag tag-tight">TIGHT</span>'
      : '<span class="tag tag-wide">WIDE</span>';
  }

  function statusBadge(r) {
    let label = r.status_label || (r.status === "forming" || r.is_forming ? "Forming" : String(r.status || "Confirmed").replace(/_/g, " "));
    const isForming = r.is_forming || r.status === "forming";
    if (isForming && !getEtClock().marketOpen) {
      const m = String(state.summary?.generated_at_et || "").match(/(\d{2}:\d{2})/);
      if (m) label = `${label} @ ${m[1]}`;
    }
    return `<span class="tag ${isForming ? "tag-forming" : "tag-confirmed"}">${esc(label)}</span>`;
  }

  function fmtPct(v) {
    const n = Number(v);
    if (!Number.isFinite(n)) return "-";
    const cls = n >= 0 ? "pos" : "neg";
    const sign = n > 0 ? "+" : "";
    return `<span class="${cls}">${sign}${n.toFixed(2)}%</span>`;
  }

  function fmtRisk(v) {
    const n = Number(v);
    if (!Number.isFinite(n)) return "-";
    const cls = n <= 5.0 ? "risk-low" : n <= 8.0 ? "risk-med" : "risk-high";
    return `<span class="${cls}">${n.toFixed(2)}%</span>`;
  }

  // ---- Top Pills & Hero Strip (Non-Duplicate) ----
  function renderTopAndHero() {
    const s = state.summary;
    const pillsEl = document.getElementById("statusPills");
    if (!s) return;

    const clk = getEtClock();
    const fresh = getFreshnessInfo();
    const marketText = clk.isHoliday ? "Market Holiday" : clk.marketOpen ? (clk.isEarlyClose ? "Open (13:00 close)" : "Market Open") : "Market Closed";
    const marketCls = clk.isHoliday ? "pill-closed" : clk.marketOpen ? "pill-live" : "pill-closed";
    const counts = s.universe_counts || {};

    if (pillsEl) {
      pillsEl.innerHTML = [
        `<span class="pill ${marketCls}">${esc(marketText)}</span>`,
        `<span class="pill ${fresh.cls}">${esc(fresh.text)}</span>`,
        `<span class="pill pill-muted">S&amp;P 500: ${esc(counts.SP500 ?? 0)} | Nasdaq-100: ${esc(counts.NDX ?? 0)}${counts.LiquidNYSE != null ? ` | NYSE $10+: ${esc(counts.LiquidNYSE)}` : counts.ExtendedLiquid != null ? ` | NYSE $10+: ${esc(counts.ExtendedLiquid)}` : ""}${counts.LiquidNASDAQ != null ? ` | Nasdaq $10+: ${esc(counts.LiquidNASDAQ)}` : ""}</span>`,
      ].join("");
    }

    const hm = document.getElementById("heroMarketStatus");
    const hl = document.getElementById("heroLastScan");
    const hc = document.getElementById("heroCoverageText");
    if (hm) hm.textContent = marketText;
    if (hl) hl.textContent = s.generated_at_et || "-";

    const evalN = s.evaluated_count ?? (s.results?.[state.tf]?.evaluated ?? 0);
    const skipN = s.skipped_count ?? 0;
    if (hc) hc.textContent = `${evalN} evaluated, ${skipN} skipped`;

    const hp = document.getElementById("heroMarketPillText");
    const hf = document.getElementById("heroFreshPill");
    const mc = document.getElementById("mobileMarketChip");
    if (hp) hp.textContent = marketText;
    if (hf) hf.textContent = fresh.text;
    if (mc) mc.innerHTML = `<span class="dot"></span>${esc(clk.marketOpen ? "OPEN" : clk.isHoliday ? "HOLIDAY" : "CLOSED")}`;

    const uAll = document.getElementById("univCountAll");
    const uFno = document.getElementById("univCountFno");
    const uIpo = document.getElementById("univCountIpo");
    const uNyse = document.getElementById("univCountNyse");
    const fnoN = Number(counts.SP500 ?? 0);
    const ipoN = Number(counts.NDX ?? 0);
    const nyseN = counts.LiquidNYSE ?? counts.ExtendedLiquid ?? counts.NYSEOther;
    const uNasdaq = document.getElementById("univCountNasdaq");
    if (uNasdaq) uNasdaq.textContent = counts.LiquidNASDAQ != null ? String(counts.LiquidNASDAQ) : "-";
    if (uAll) uAll.textContent = String(counts.TotalUnique ?? counts.ALL ?? (fnoN + ipoN));
    if (uFno) uFno.textContent = String(fnoN);
    if (uIpo) uIpo.textContent = String(ipoN);
    if (uNyse) uNyse.textContent = nyseN != null ? String(nyseN) : "-";

    const pop = document.getElementById("skippedPopover");
    if (pop) {
      const skipped = s.skipped_symbols || [];
      pop.innerHTML = skipped.length
        ? `<strong>Skipped symbols (${skipped.length})</strong><div style="margin-top:4px;">${esc(skipped.slice(0, 80).join(", "))}${skipped.length > 80 ? ` ... +${skipped.length - 80} more` : ""}</div>`
        : "<strong>No symbols skipped</strong>";
    }
  }

  function renderKpis(breakouts, watchlist, evaluated) {
    const tightWatch = watchlist.filter((r) => r.is_tight_coil).length;
    const ready4 = watchlist.filter((r) => Number(r.readiness_score) >= 4).length;

    const crumbTf = document.getElementById("breadcrumbTf");
    if (crumbTf) crumbTf.textContent = state.tf.toUpperCase();

    const cards = [
      { label: `Breakouts (${state.tf.toUpperCase()})`, val: breakouts.length, cls: "pos", badge: "TRIGGER", bg: "bg-mint", sub: `${evaluated} scanned` },
      { label: "Coiling Watchlist", val: watchlist.length, cls: "", badge: "COIL", bg: "bg-yellow", sub: "Pre-breakout setups" },
      { label: "TIGHT Coils", val: tightWatch, cls: "pos", badge: "TIGHT", bg: "bg-cyan", sub: "Strict narrow box" },
      { label: "Ready 4/4", val: ready4, cls: "", badge: "SCORE", bg: "bg-coral", sub: "All 4 readiness checks" },
    ];
    document.getElementById("kpiGrid").innerHTML = cards
      .map(
        (c) => `
      <div class="bento-cell">
        <div class="bento-cell-top">
          <span class="bento-label">${esc(c.label)}</span>
          <span class="bento-tag ${c.bg}">${esc(c.badge)}</span>
        </div>
        <div class="bento-val ${c.cls}">${esc(c.val)}</div>
        <div class="bento-sub">${esc(c.sub)}</div>
      </div>`
      )
      .join("");
  }

  // ---- Header Tooltips ("?") & How It Works Drawer ----
  function getTermDefinition(term) {
    const terms = (state.summary && state.summary.rules && state.summary.rules.terms) || {};
    if (terms[term]) return terms[term];
    const fallback = {
      "CoilW%": "Consolidation box height as % of close.",
      DryVol: "Average volume inside the coil is lower than prior baseline volume.",
      RVol: "Time-of-day Relative Volume comparing cumulative 15m volume vs past 20 sessions.",
      Conf: "Confluence across other timeframes (1W / 1D / 1H).",
      "Dist%": "Percent distance below the breakout trigger price.",
      Ready: "Pre-breakout tightness score (0-4): contraction, compact box, DryVol, EMA9 hug.",
      "Risk%": "Stop distance from entry/trigger to coil low.",
      "RSI(14)": "14-period Wilder RSI measuring momentum strength.",
      "RS SPY": "20-bar percentage outperformance of the stock relative to the S&P 500 ETF (SPY).",
      "2R Target": "Projected 2:1 Reward:Risk price target = Entry + 2 * (Entry - Stop).",
      Sector: "GICS-style sector classification (via Yahoo Finance).",
      "52W High%": "Percent distance of close from the 52-week (252-session) daily high (0.00% = at high).",
    };
    return fallback[term] || "";
  }

  function showTermPopover(term, anchorEl) {
    const pop = document.getElementById("termPopover");
    const title = document.getElementById("termPopoverTitle");
    const body = document.getElementById("termPopoverBody");
    if (!pop || !title || !body) return;
    title.textContent = term;
    body.textContent = getTermDefinition(term);
    pop.classList.remove("hidden");

    const rect = anchorEl.getBoundingClientRect();
    const top = Math.min(window.innerHeight - 160, rect.bottom + 8);
    const left = Math.max(16, Math.min(window.innerWidth - 296, rect.left));
    pop.style.top = `${top}px`;
    pop.style.left = `${left}px`;
  }

  function closeTermPopover() {
    document.getElementById("termPopover")?.classList.add("hidden");
  }

  function renderDrawerContent() {
    const body = document.getElementById("drawerBody");
    if (!body) return;
    const rData = state.summary && state.summary.rules;
    if (!rData) {
      body.innerHTML = '<div class="empty-state-box">Rules documentation loads with summary.json.</div>';
      return;
    }
    const rulesHtml = (rData.rules || [])
      .map(
        (r) => `
      <div class="drawer-card">
        <strong>${esc(r.label)} ${r.counts_toward_ready ? '<span class="ready-badge">Counts toward Ready</span>' : ""}</strong>
        <div><b>Threshold:</b> ${esc(r.threshold)}</div>
        <div style="margin-top:3px;color:var(--muted);">${esc(r.explanation)}</div>
        ${r.ready_criterion ? `<div style="margin-top:3px;"><em>${esc(r.ready_criterion)}</em></div>` : ""}
      </div>`
      )
      .join("");

    const termsHtml = Object.entries(rData.terms || {})
      .map(
        ([k, v]) => `
      <div class="drawer-card">
        <strong>${esc(k)}</strong>
        <div>${esc(v)}</div>
      </div>`
      )
      .join("");

    body.innerHTML = `<h3>Screening Rules</h3>${rulesHtml}<h3>Metrics &amp; Scoring Terms</h3>${termsHtml}`;
  }

  function openDrawer(triggerEl) {
    renderDrawerContent();
    state.lastFocusedEl = triggerEl || document.activeElement;
    document.getElementById("drawerBackdrop")?.classList.remove("hidden");
    const drawer = document.getElementById("rulesDrawer");
    if (drawer) {
      drawer.classList.remove("hidden");
      drawer.focus();
    }
  }

  function closeDrawer() {
    document.getElementById("rulesDrawer")?.classList.add("hidden");
    document.getElementById("drawerBackdrop")?.classList.add("hidden");
    if (state.lastFocusedEl && typeof state.lastFocusedEl.focus === "function") {
      state.lastFocusedEl.focus();
      state.lastFocusedEl = null;
    }
  }

  // ---- Sorting ----
  function sortRows(tableId, rows, cols) {
    const s = state.sort[tableId];
    if (!s || !cols[s.idx] || !cols[s.idx].sort) return rows;
    const get = cols[s.idx].sort;
    const dir = s.dir === "desc" ? -1 : 1;
    const isNil = (v) => v == null || (typeof v === "number" && Number.isNaN(v));
    return rows.slice().sort((a, b) => {
      const x = get(a);
      const y = get(b);
      if (isNil(x) && isNil(y)) return 0;
      if (isNil(x)) return 1;
      if (isNil(y)) return -1;
      if (typeof x === "string" || typeof y === "string") {
        return String(x).localeCompare(String(y)) * dir;
      }
      return (x - y) * dir;
    });
  }

  function wireSort(table, tableId) {
    table.querySelectorAll("th.sortable").forEach((th) => {
      const toggle = () => {
        const idx = Number(th.getAttribute("data-idx"));
        const cur = state.sort[tableId];
        if (cur && cur.idx === idx) {
          if (cur.dir === "asc") state.sort[tableId] = { idx, dir: "desc" };
          else delete state.sort[tableId];
        } else {
          state.sort[tableId] = { idx, dir: "asc" };
        }
        renderTables();
        const again = document.querySelector(`#${tableId} th[data-idx="${idx}"]`);
        if (again) again.focus();
      };
      th.addEventListener("click", (e) => {
        if (e.target.closest(".th-help")) return;
        toggle();
      });
      th.addEventListener("keydown", (e) => {
        if (e.target.closest(".th-help")) return;
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          toggle();
        }
      });
    });

    table.querySelectorAll(".th-help").forEach((btn) => {
      const open = (e) => {
        e.stopPropagation();
        showTermPopover(btn.getAttribute("data-term"), btn);
      };
      btn.addEventListener("click", open);
      btn.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          open(e);
        }
      });
    });
  }

  function renderHeaderCell(c, i, sortState) {
    const helpBtn = HEADER_TERMS.has(c.label)
      ? `<button type="button" class="th-help" data-term="${esc(c.label)}" aria-label="Explain ${esc(c.label)}">?</button>`
      : "";
    if (!c.sort) return `<th><span class="th-inner">${esc(c.label)}${helpBtn}</span></th>`;
    const active = sortState && sortState.idx === i;
    const aria = active ? (sortState.dir === "desc" ? "descending" : "ascending") : "none";
    const arrow = active ? (sortState.dir === "desc" ? "&#9660;" : "&#9650;") : "";
    return `<th class="sortable" data-idx="${i}" tabindex="0" aria-sort="${aria}" title="Sort by ${esc(c.label)}"><span class="th-inner">${esc(c.label)}${helpBtn}<span class="sort-ind" aria-hidden="true">${arrow}</span></span></th>`;
  }

  function renderTable(tableId, storeKey, rows, cols, emptyTitle, emptyHint) {
    const table = document.getElementById(tableId);
    const s = state.sort[tableId];
    const sorted = sortRows(tableId, rows, cols);
    state.renderedRows[storeKey] = sorted;

    const thead = `<thead><tr>${cols.map((c, i) => renderHeaderCell(c, i, s)).join("")}</tr></thead>`;
    if (!sorted.length) {
      table.innerHTML = `${thead}<tbody><tr><td class="empty-row" colspan="${cols.length}"><div class="empty-state-box"><strong>${esc(emptyTitle)}</strong><div>${esc(emptyHint)}</div></div></td></tr></tbody>`;
      wireSort(table, tableId);
      return;
    }
    const tbody = sorted
      .map((r) => {
        const sel = state.selectedSymbol === r.symbol;
        const lowQual = storeKey === "breakouts" && (!r.is_tight_coil || !r.coil_dry_vol);
        const clsList = [sel ? "selected" : "", lowQual ? "row-low-quality" : ""].filter(Boolean).join(" ");
        const tds = cols.map((c) => `<td>${c.render(r)}</td>`).join("");
        return `<tr class="${clsList}" data-symbol="${esc(r.symbol)}" data-tf="${esc(r.timeframe || "")}" tabindex="0"${sel ? ' aria-current="true"' : ""}>${tds}</tr>`;
      })
      .join("");
    table.innerHTML = `${thead}<tbody>${tbody}</tbody>`;
    wireSort(table, tableId);
    wireStarButtons(table);

    table.querySelectorAll("tbody tr[data-symbol]").forEach((tr) => {
      const open = () => {
        state.activeTableKey = storeKey;
        const tf = tr.getAttribute("data-tf") || state.tf;
        selectSymbol(tr.getAttribute("data-symbol"), tf, true);
      };
      tr.addEventListener("click", open);
      tr.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          open();
        }
      });
    });
  }

  function renderMobileCards(containerId, storeKey, rows, emptyTitle, emptyHint) {
    const host = document.getElementById(containerId);
    if (!host) return;
    if (!rows.length) {
      host.innerHTML = `<div class="empty-state-box"><strong>${esc(emptyTitle)}</strong><div>${esc(emptyHint)}</div></div>`;
      return;
    }
    host.innerHTML = rows
      .map((r) => {
        const sym = esc(r.symbol);
        const isSelected = state.selectedSymbol === r.symbol;
        const lowQual = storeKey === "breakouts" && (!r.is_tight_coil || !r.coil_dry_vol);
        if (storeKey === "forward") {
          const isStarred = state.starred.has(String(r.symbol).toUpperCase());
          return `
          <div class="m-card" data-symbol="${sym}" data-tf="${esc(r.timeframe || "")}">
            <div class="m-card-top">
              <div style="display:flex;align-items:center;gap:6px;">
                <button type="button" class="star-btn${isStarred ? " starred" : ""}" data-star="${sym}" aria-pressed="${isStarred ? "true" : "false"}" aria-label="Star ${sym}">${isStarred ? "&#9733;" : "&#9734;"}</button>
                <strong>${sym} (${esc(tradeTfLabel(r))})</strong>${earningsBadgeHtml(r.earnings_next)}
              </div>
              <div>${fmtTradeStatus(r)}</div>
            </div>
            <div class="m-card-grid">
              <div class="m-kv"><span>Triggered</span>${esc(fmtSignalTime(r.trigger_ts))}</div>
              <div class="m-kv"><span>Entry</span>${r.entry_price != null ? fmtNum(r.entry_price) : "next open"}</div>
              <div class="m-kv"><span>R now / exit</span>${fmtR(r.r_multiple)}</div>
              <div class="m-kv"><span>Stop</span>${fmtNum(r.stop)}</div>
              <div class="m-kv"><span>${isTrendTrade(r) ? "Exit rule" : "2R Target"}</span>${tradeTargetHtml(r)}</div>
              <div class="m-kv"><span>Last / Exit</span>${fmtNum(r.last_or_exit)}</div>
            </div>
            ${["PENDING", "OPEN"].includes(r.status) ? `<div class="m-card-foot"><div></div>${buyButtonHtml(r, r._buy_src)}</div>` : ""}
          </div>`;
        }
        if (storeKey === "signals") {
          return `
          <div class="m-card" data-symbol="${sym}" data-tf="${esc(r.timeframe || "")}">
            <div class="m-card-top"><strong>${sym} (${esc(String(r.timeframe || "").toUpperCase())})</strong>${fmtSignalCell("confirmed", r.confirmed)}</div>
            <div class="m-card-grid">
              <div class="m-kv"><span>Time</span>${esc(fmtSignalTime(r.timestamp))}</div>
              <div class="m-kv"><span>Close</span>${fmtNum(r.close)}</div>
              <div class="m-kv"><span>+5b / Latest</span>${r.ret_5b_pct != null ? fmtPct(r.ret_5b_pct) : "-"} / ${r.ret_latest_pct != null ? fmtPct(r.ret_latest_pct) : "-"}</div>
            </div>
          </div>`;
        }
        const secondMetric = storeKey === "breakouts"
          ? `<div class="m-kv"><span>Chg%</span>${fmtPct(r.pct_change)}</div>`
          : `<div class="m-kv"><span>Dist%</span>${fmtNum(r.dist_to_breakout_pct)}%</div>`;
        const tags = [
          univBadge(r.universe),
          coilBadge(r),
          r.readiness_score != null ? `<span class="tag tag-fno">Ready ${esc(r.readiness_score)}/4</span>` : "",
          earningsBadgeHtml(r.earnings_days != null ? { date: r.earnings_date, days: r.earnings_days, time: r.earnings_time, est: r.earnings_est } : null),
        ].join(" ");
        const detailsHtml = `
          <div><span>2R Target:</span> ${fmtNum(r.target_2r)}</div>
          <div><span>RSI(14):</span> ${fmtNum(r.rsi14, 1)}</div>
          <div><span>RS SPY:</span> ${r.rs_spy_pct != null ? `${fmtNum(r.rs_spy_pct)}%` : "-"}</div>
          <div><span>Sector:</span> ${esc(r.sector || "-")}</div>
          <div><span>CoilW%:</span> ${fmtNum(r.coil_width_pct)}%</div>
          <div><span>Contr:</span> ${fmtNum(r.contraction_ratio)}</div>
          <div><span>DryVol:</span> ${r.coil_dry_vol ? "Yes" : "No"}</div>
          <div><span>Conf:</span> ${esc(r.confluence || "-")}</div>
          ${r.rvol_ratio != null ? `<div><span>RVol:</span> ${fmtNum(r.rvol_ratio)}x</div>` : ""}
          ${(r.failed_rules || []).length ? `<div style="grid-column:1/-1;"><span>Failed:</span> ${esc(r.failed_rules.map(humanRule).join(", "))}</div>` : ""}
        `;
        const isStarred = state.starred.has(String(r.symbol).toUpperCase());
        return `
        <div class="m-card ${isSelected ? "selected" : ""} ${lowQual ? "row-low-quality" : ""}" data-symbol="${sym}">
          <div class="m-card-top">
            <div style="display:flex;align-items:center;gap:6px;">
              <button type="button" class="star-btn${isStarred ? " starred" : ""}" data-star="${sym}" aria-pressed="${isStarred ? "true" : "false"}" aria-label="Star ${sym}">${isStarred ? "&#9733;" : "&#9734;"}</button>
              <div><strong>${sym}</strong> ${lowQual && !r.is_tight_coil ? '<span class="low-quality-note">Wide coil, lower quality</span>' : ""}</div>
            </div>
            ${statusBadge(r)}
          </div>
          <div class="m-card-grid">
            <div class="m-kv"><span>Close</span>${fmtNum(r.close)}</div>
            ${secondMetric}
            <div class="m-kv"><span>Risk%</span>${fmtRisk(r.risk_pct)}</div>
            <div class="m-kv"><span>Breakout</span>${fmtNum(r.breakout_level)}</div>
            <div class="m-kv"><span>Stop</span>${fmtNum(r.stop)}</div>
          </div>
          <div class="m-card-foot">
            <div>${tags}</div>
            <button type="button" class="btn-sm m-details-btn" aria-expanded="false">Details</button>
          </div>
          <div class="m-details-body hidden">${detailsHtml}</div>
        </div>`;
      })
      .join("");

    host.querySelectorAll(".m-details-btn").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const card = btn.closest(".m-card");
        const body = card && card.querySelector(".m-details-body");
        if (!body) return;
        const hidden = body.classList.toggle("hidden");
        btn.setAttribute("aria-expanded", hidden ? "false" : "true");
        btn.textContent = hidden ? "Details" : "Hide";
      });
    });

    host.querySelectorAll(".m-card[data-symbol]").forEach((card) => {
      card.addEventListener("click", () => {
        state.activeTableKey = storeKey;
        const tf = card.getAttribute("data-tf") || state.tf;
        selectSymbol(card.getAttribute("data-symbol"), tf, true);
      });
    });
    wireStarButtons(host);
  }

  function renderEarlyEntryStrip() {
    const host = document.getElementById("earlyEntryStrip");
    if (!host) return;
    const list = (state.summary && state.summary.early_entries) || [];
    const filtered = list.filter((item) => {
      if (!universeMatch(item.universe, state.univ)) return false;
      if (state.sectorFilter !== "ALL" && (item.sector || "Other") !== state.sectorFilter) return false;
      if (state.starredOnly && !state.starred.has(String(item.symbol).toUpperCase())) return false;
      return true;
    });
    if (!filtered.length) {
      host.classList.add("hidden");
      host.innerHTML = "";
      return;
    }
    host.classList.remove("hidden");
    const pills = filtered
      .slice(0, 12)
      .map((item) => {
        const tfsLabel = (item.trigger_tfs || [item.trigger_tf]).map((t) => String(t).toUpperCase()).join("+");
        const tightTag = item.is_tight_1d ? '<span class="early-tight">1D TIGHT</span>' : '<span class="early-tight">1D COIL</span>';
        return `<button type="button" class="press early-pill" data-early-sym="${esc(item.symbol)}" data-early-tf="${esc(item.trigger_tf)}"><strong>${esc(item.symbol)}</strong>${tightTag}<span class="early-trig">${esc(tfsLabel)} Trigger @ ${fmtNum(item.close)}</span></button>`;
      })
      .join("");
    host.innerHTML = `<div class="early-head"><span class="idx-chip bg-mint">EARLY ENTRY</span><span class="label-mono">1D Coils breaking out early on 1H</span></div><div class="early-pills">${pills}</div>`;
    host.querySelectorAll(".early-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sym = btn.getAttribute("data-early-sym");
        const tf = btn.getAttribute("data-early-tf") || "1h";
        if (sym) selectSymbol(sym, tf, true);
      });
    });
  }

  function renderTables() {
    if (!state.summary) return;
    const clk = getEtClock();
    const tfData = (state.summary.results || {})[state.tf] || {};
    const breakouts = applyBestSetupsOrder(filterRows(tfData.breakouts), true);
    const watchlist = applyBestSetupsOrder(filterRows(tfData.watchlist), false);
    const nearMisses = filterRows(tfData.near_misses);

    document.getElementById("breakoutCount").textContent = String(breakouts.length);
    document.getElementById("watchlistCount").textContent = String(watchlist.length);
    document.getElementById("nearMissCount").textContent = String(nearMisses.length);
    renderTopAndHero();
    renderSectorStrip();
    renderMarketCheck();
    renderPositions();
    renderPullbacks();
    renderMomentum();
    renderEarlyEntryStrip();
    renderKpis(breakouts, watchlist, tfData.evaluated ?? 0);
    syncUrlState();

    const n = (k) => (r) => (r[k] == null || r[k] === "" ? null : Number(r[k]));
    const flag = (k) => (r) => (r[k] ? 1 : 0);
    const str = (k) => (r) => String(r[k] ?? "");
    const earningsBadge = (r) => earningsBadgeHtml(r.earnings_days != null ? { date: r.earnings_date, days: r.earnings_days, time: r.earnings_time, est: r.earnings_est } : null);
    const fmt52w = (v) => {
      const val = Number(v);
      if (!Number.isFinite(val)) return "-";
      const cls = val >= -5.0 ? "pos" : val >= -15.0 ? "" : "neg";
      return `<span class="${cls}">${val.toFixed(2)}%</span>`;
    };
    const symCol = {
      label: "Symbol",
      render: (r) => {
        const s = esc(r.symbol);
        const on = state.starred.has(String(r.symbol).toUpperCase());
        return `<span class="sym-cell"><button type="button" class="star-btn${on ? " starred" : ""}" data-star="${s}" aria-pressed="${on ? "true" : "false"}" aria-label="Star ${s}">${on ? "&#9733;" : "&#9734;"}</button><strong>${s}</strong>${earningsBadge(r)}${optionsBadgeHtml(s)}</span>`;
      },
      sort: str("symbol"),
    };
    const sectorCol = { label: "Sector", render: (r) => `<span class="sector-txt">${esc(r.sector || "-")}</span>`, sort: str("sector") };
    const high52Col = { label: "52W High%", render: (r) => fmt52w(r.pct_from_52w_high), sort: n("pct_from_52w_high") };
    const rsCol = { label: "RS SPY", render: (r) => (r.rs_spy_pct != null ? fmtPct(r.rs_spy_pct) : "-"), sort: n("rs_spy_pct") };
    const rsiCol = { label: "RSI(14)", render: (r) => fmtNum(r.rsi14, 1), sort: n("rsi14") };
    const targetCol = { label: "2R Target", render: (r) => fmtNum(r.target_2r), sort: n("target_2r") };
    const univCol = { label: "Univ", render: (r) => univBadge(r.universe), sort: str("universe") };
    const coilCol = {
      label: "Coil",
      render: (r) => {
        const note = !r.is_tight_coil
          ? '<span class="low-quality-note">Wide coil, lower quality</span>'
          : !r.coil_dry_vol
          ? '<span class="low-quality-note">Lower dry-vol quality</span>'
          : "";
        return `${coilBadge(r)}${note}`;
      },
      sort: flag("is_tight_coil"),
    };
    const statusCol = { label: "Status", render: statusBadge, sort: str("status") };
    const closeCol = { label: "Close", render: (r) => fmtNum(r.close), sort: n("close") };
    const stopCol = { label: "Stop", render: (r) => fmtNum(r.stop), sort: n("stop") };
    const riskCol = { label: "Risk%", render: (r) => fmtRisk(r.risk_pct), sort: n("risk_pct") };
    const coilWCol = { label: "CoilW%", render: (r) => `${fmtNum(r.coil_width_pct)}%`, sort: n("coil_width_pct") };
    const dryCol = { label: "DryVol", render: (r) => (r.coil_dry_vol ? "Yes" : "No"), sort: flag("coil_dry_vol") };
    const confCol = { label: "Conf", render: (r) => esc(r.confluence || "-"), sort: str("confluence") };

    const emptyBkTitle = !clk.marketOpen
      ? "Market closed, showing last session"
      : `No breakouts yet today on ${state.tf.toUpperCase()}`;
    const emptyBkHint = !clk.marketOpen
      ? `No breakouts in the last session match your current filters. Next scan around ${nextScanHint()}.`
      : `Next scan around ${nextScanHint()}. Try another timeframe or relax filters.`;

    renderTable(
      "breakoutTable",
      "breakouts",
      breakouts,
      [
        symCol,
        univCol,
        sectorCol,
        coilCol,
        statusCol,
        closeCol,
        { label: "Chg%", render: (r) => fmtPct(r.pct_change), sort: n("pct_change") },
        { label: "Breakout", render: (r) => fmtNum(r.breakout_level), sort: n("breakout_level") },
        stopCol,
        targetCol,
        riskCol,
        coilWCol,
        dryCol,
        rsiCol,
        rsCol,
        high52Col,
        { label: "RVol", render: (r) => (r.rvol_ratio != null ? `${fmtNum(r.rvol_ratio)}x` : "-"), sort: n("rvol_ratio") },
        confCol,
        { label: "Setup", render: (r) => esc(r.setup || "-"), sort: str("setup") },
      ],
      emptyBkTitle,
      emptyBkHint
    );
    renderMobileCards("breakoutMobileCards", "breakouts", state.renderedRows.breakouts, emptyBkTitle, emptyBkHint);

    const emptyWlHint = !clk.marketOpen
      ? `Market closed, showing last session. Try switching timeframe or clearing filters.`
      : `Try viewing All Equities or switching timeframe.`;
    renderTable(
      "watchlistTable",
      "watchlist",
      watchlist,
      [
        symCol,
        univCol,
        sectorCol,
        coilCol,
        { label: "Ready", render: (r) => `<strong>${esc(r.readiness_score)}/4</strong>`, sort: n("readiness_score") },
        closeCol,
        { label: "Trigger", render: (r) => fmtNum(r.breakout_level), sort: n("breakout_level") },
        { label: "Dist%", render: (r) => `${fmtNum(r.dist_to_breakout_pct)}%`, sort: n("dist_to_breakout_pct") },
        stopCol,
        riskCol,
        coilWCol,
        dryCol,
        rsiCol,
        rsCol,
        high52Col,
        confCol,
        statusCol,
      ],
      "No coiling setups match your filters",
      emptyWlHint
    );
    renderMobileCards("watchlistMobileCards", "watchlist", state.renderedRows.watchlist, "No coiling setups match your filters", emptyWlHint);

    renderTable(
      "nearMissTable",
      "near_misses",
      nearMisses,
      [
        symCol,
        univCol,
        closeCol,
        coilWCol,
        { label: "Dist%", render: (r) => `${fmtNum(r.dist_to_breakout_pct)}%`, sort: n("dist_to_breakout_pct") },
        {
          label: "Failed Rules",
          render: (r) => {
            const f = r.failed_rules || [];
            return f.length ? f.map((x) => `<span class="rule-chip">${esc(humanRule(x))}</span>`).join(" ") : "-";
          },
          sort: (r) => (r.failed_rules || []).length,
        },
      ],
      "No near misses for this filter",
      "Clear symbol search or relax coil/volume filters to inspect near misses."
    );
    renderMobileCards("nearMissMobileCards", "near_misses", state.renderedRows.near_misses, "No near misses for this filter", "Clear search or adjust toggles.");

    if (!state.selectedSymbol) {
      const firstRow = breakouts[0] || watchlist[0] || nearMisses[0];
      if (firstRow) selectSymbol(firstRow.symbol, state.tf, false);
    }
    renderOutcomesView();
  }

  // ---- Signals Log & Track Record ----
  const SIGNAL_LABELS = {
    timestamp: "Time",
    timeframe: "TF",
    symbol: "Symbol",
    close: "Close",
    confirmed: "Status",
    ret_5b_pct: "+5b Ret%",
    ret_latest_pct: "Latest%",
  };

  function dedupeSignals(rows) {
    const seen = new Map();
    for (const r of rows) {
      const key = r.timestamp && r.symbol ? [r.timestamp, r.timeframe, r.symbol].join("|") : JSON.stringify(r);
      const prev = seen.get(key);
      if (!prev || (String(r.confirmed) === "True" && String(prev.confirmed) !== "True")) seen.set(key, r);
    }
    return Array.from(seen.values()).sort((a, b) => String(b.timestamp || "").localeCompare(String(a.timestamp || "")));
  }

  function fmtSignalCell(key, val) {
    if (key === "timestamp") return esc(fmtSignalTime(val));
    if (key === "timeframe") return esc(String(val || "").toUpperCase());
    if (key === "symbol") return `<strong>${esc(val)}</strong>`;
    if (key === "close") return fmtNum(val);
    if (key === "ret_5b_pct" || key === "ret_latest_pct") return val !== "" && val != null ? fmtPct(val) : '<span class="muted-dash">&ndash;</span>';
    if (key === "confirmed") {
      const v = String(val ?? "").toLowerCase();
      if (v === "true") return '<span class="tag tag-confirmed">Confirmed</span>';
      if (v === "false") return '<span class="tag tag-forming">Unconfirmed</span>';
      if (v === "faded") return '<span class="rule-chip">Faded</span>';
      return '<span class="muted-dash">&ndash;</span>';
    }
    return esc(val);
  }

  // ---- Triggered Trades ledger (summary.trades) ----
  const TRADE_STATUS_TAGS = {
    PENDING: ["tag-fno", "Pending entry"],
    OPEN: ["tag-tracking", "Open"],
    TARGET: ["tag-hit-target", "Target hit"],
    STOPPED: ["tag-hit-sl", "Stopped out"],
    FAILED: ["tag-hit-sl", "Failed breakout"],
    EXPIRED: ["tag-closed", "Expired"],
    EMA_EXIT: ["tag-closed", "21 EMA exit"],
    SKIPPED: ["tag-closed", "Skipped"],
  };

  // 1D / 1W trades exit on a daily / weekly close below that timeframe's 21 EMA instead of at a 2R target.
  const TREND_EXIT_RULES = { weekly_ema21: 21, daily_ema21: 21, pullback_ema50: 50, pullback_half21: 21, pullback_ema50x2: 50 };

  function isTrendTrade(t) {
    return !!t && t.exit_rule in TREND_EXIT_RULES;
  }

  function trendWords(t) {
    const span = TREND_EXIT_RULES[t.exit_rule] || 21;
    return t.exit_rule === "weekly_ema21"
      ? { tf: "weekly", Tf: "Weekly", period: "week", span }
      : { tf: "daily", Tf: "Daily", period: "day", span };
  }

  function tradeEma(t) {
    if (trendWords(t).span === 50) return t.ema50;
    return t.ema21 != null ? t.ema21 : t.weekly_ema21;
  }

  function tradeTargetHtml(t) {
    if (!isTrendTrade(t)) return fmtNum(t.target);
    const w = trendWords(t);
    const v = tradeEma(t);
    const ema = v != null ? `<div class="cell-sub">${w.span} EMA ${esc(fmtNum(v))}</div>` : "";
    const two = t.exit_rule === "pullback_ema50x2";
    const cb = two && t.closes_below_ema ? `<div class="cell-sub neg" title="Closed below the 50 EMA last session: a second close below exits">1 close below</div>` : "";
    return `<span title="No fixed target: exits when ${two ? "two days in a row close" : `a ${w.period} closes`} below the ${w.tf} ${w.span} EMA">${two ? "2 closes < " : `${w.Tf} `}${w.span} EMA</span>${ema}${cb}`;
  }

  function fmtR(v) {
    const n = Number(v);
    if (v == null || v === "" || !Number.isFinite(n)) return '<span class="muted-dash">&ndash;</span>';
    return `<span class="${n >= 0 ? "pos" : "neg"}">${n > 0 ? "+" : ""}${n.toFixed(2)}R</span>`;
  }

  function fmtTradeStatus(t) {
    const st = String(t.status || "PENDING").toUpperCase();
    const [cls, label] = TRADE_STATUS_TAGS[st] || ["tag-closed", st];
    const maxS = (state.summary && state.summary.trades && state.summary.trades.max_sessions) || 20;
    const suffix = st === "OPEN" ? ` D${t.sessions_held || 1}/${t.max_sessions || maxS}` : "";
    let html = `<span class="tag ${cls}" title="${esc(t.exit_reason || "")}">${esc(label + suffix)}</span>`;
    if (st === "OPEN" && t.below_breakout) {
      html += ` <span class="tag tag-warn" title="Last price is back below the breakout level ${esc(fmtNum(t.breakout_level))}. The trade fails if the session closes there.">Below breakout</span>`;
    }
    if (st === "OPEN" && t.below_ema && isTrendTrade(t)) {
      const w = trendWords(t);
      html += ` <span class="tag tag-warn" title="Last price is below the ${w.tf} ${w.span} EMA (${esc(fmtNum(tradeEma(t)))}). The trade exits if the ${w.period} closes there.">Below ${w.tf} ${w.span} EMA</span>`;
    }
    return html;
  }

  function tradeTfLabel(t) {
    return (t.timeframes || [t.trigger_tf]).map((x) => String(x).toUpperCase()).join("+");
  }

  function tradeRows() {
    const tv = state.summary && state.summary.trades;
    const items = (tv && tv.items) || [];
    const q = state.search.trim().toUpperCase();
    return items
      .map((t) => Object.assign({}, t, { timeframe: t.trigger_tf, last_or_exit: t.exit_price ?? t.last_price }))
      .filter((t) => {
        if (state.forwardTf !== "ALL" && !(t.timeframes || []).includes(state.forwardTf)) return false;
        const active = t.status === "OPEN" || t.status === "PENDING";
        if (state.tradeStatus === "ACTIVE" && !active) return false;
        if (state.tradeStatus === "CLOSED" && active) return false;
        if (state.starredOnly && !state.starred.has(String(t.symbol).toUpperCase())) return false;
        if (q && !String(t.symbol).toUpperCase().includes(q)) return false;
        return true;
      });
  }

  const BREAKDOWN_MIN_CLOSED = 10;

  function renderBreakdownTable(breakdowns) {
    const table = document.getElementById("breakdownTable");
    if (!table) return;
    const dim = breakdowns[state.breakdownDim];
    const groups = (dim && dim.groups) || [];
    const head = `<thead><tr><th>${esc((dim && dim.label) || "Group")}</th><th>Trades</th><th>Open</th><th>Closed</th><th>Win Rate</th><th>Avg R</th><th>Total R</th><th>Avg Win</th><th>Avg Loss</th><th>Avg Best R</th></tr></thead>`;
    if (!groups.length) {
      table.innerHTML = `${head}<tbody><tr><td class="empty-row" colspan="10"><div class="empty-state-box"><strong>No trades yet</strong><div>Results appear once breakouts are tracked.</div></div></td></tr></tbody>`;
      return;
    }
    const pctCell = (v) => (v == null ? '<span class="muted-dash">&ndash;</span>' : `${fmtNum(v, 1)}%`);
    const body = groups
      .map((g) => {
        const thin = (g.closed || 0) < BREAKDOWN_MIN_CLOSED;
        return `<tr class="${thin ? "row-low-quality" : ""}" title="${thin ? `Only ${g.closed || 0} closed trades` : ""}">
          <td><strong>${esc(g.group)}</strong></td>
          <td>${esc(g.total)}</td>
          <td>${esc(g.open)}${g.warning ? ` <span class="tag tag-warn" title="Open trades trading below their breakout">${esc(g.warning)}</span>` : ""}</td>
          <td>${esc(g.closed)}</td>
          <td>${pctCell(g.win_rate_pct)}</td>
          <td>${fmtR(g.avg_r)}</td>
          <td>${fmtR(g.total_r)}</td>
          <td>${fmtR(g.avg_win_r)}</td>
          <td>${fmtR(g.avg_loss_r)}</td>
          <td>${fmtR(g.avg_best_r)}</td>
        </tr>`;
      })
      .join("");
    table.innerHTML = `${head}<tbody>${body}</tbody>`;
  }

  function niceTicks(lo, hi, count) {
    const span = hi - lo || 1;
    const raw = span / Math.max(1, count);
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((v) => v >= raw) || raw;
    const out = [];
    for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-9; v += step) out.push(Math.round(v * 100) / 100);
    return out;
  }

  function renderRunningTotal(tv) {
    const box = document.getElementById("curveChart");
    const subEl = document.getElementById("curveSub");
    if (!box) return;
    const tf = state.curveTf;
    // Re-add R within the chosen timeframe: the server's total_r runs over all timeframes.
    let run = 0;
    const pts = ((tv && tv.curve) || [])
      .filter((p) => tf === "ALL" || p.tf === tf)
      .map((p) => { run += Number(p.r); return Object.assign({}, p, { total_r: Math.round(run * 100) / 100 }); });
    const openTrades = ((tv && tv.items) || []).filter((t) => t.status === "OPEN" && t.r_multiple != null && (tf === "ALL" || t.trigger_tf === tf));
    const openR = openTrades.reduce((a, t) => a + Number(t.r_multiple), 0);
    const signed = (v) => `${v > 0 ? "+" : v < 0 ? "−" : ""}${fmtNum(Math.abs(v))}R`;

    if (!pts.length) {
      box.innerHTML = `<div class="empty-state-box" style="margin:16px;"><strong>No closed trades yet${tf !== "ALL" ? ` on ${esc(tf.toUpperCase())}` : ""}</strong><div>The line starts once a trade hits its target or stop, fails, or expires.${openTrades.length ? ` ${openTrades.length} open trade${openTrades.length === 1 ? " is" : "s are"} at ${esc(signed(openR))} right now.` : ""}</div></div>`;
      if (subEl) subEl.textContent = "Every closed trade in the order it closed, adding up the R each one made or lost.";
      return;
    }

    // Running total starts at 0 before the first trade; the optional last point adds open trades' unrealized R.
    const totals = [0].concat(pts.map((p) => p.total_r));
    let peak = 0, worst = 0;
    totals.forEach((v) => { peak = Math.max(peak, v); worst = Math.min(worst, v - peak); });
    const last = totals[totals.length - 1];
    const withOpen = openTrades.length ? Math.round((last + openR) * 100) / 100 : null;
    if (subEl) {
      subEl.textContent = `${pts.length} closed trade${pts.length === 1 ? "" : "s"} · total ${signed(last)} · worst drop from a high ${signed(worst)}` +
        (withOpen != null ? ` · ${signed(withOpen)} counting ${openTrades.length} open` : "");
    }

    if (!box.clientWidth) return; // hidden tab: drawn when it becomes visible
    const W = Math.max(300, box.clientWidth);
    const H = W < 560 ? 220 : 280;
    const m = { t: 22, r: withOpen != null ? 76 : 56, b: 30, l: 44 };
    const n = totals.length - 1 + (withOpen != null ? 1 : 0);
    const vals = totals.concat(withOpen != null ? [withOpen] : []);
    let lo = Math.min(0, ...vals), hi = Math.max(0, ...vals);
    const pad = Math.max(0.5, (hi - lo) * 0.08);
    lo -= pad; hi += pad;
    const ticks = niceTicks(lo, hi, 4);
    lo = Math.min(lo, ticks[0]); hi = Math.max(hi, ticks[ticks.length - 1]);
    const x = (i) => m.l + (i / Math.max(1, n)) * (W - m.l - m.r);
    const y = (v) => m.t + (1 - (v - lo) / (hi - lo)) * (H - m.t - m.b);

    const grid = ticks.map((v) => `<line class="curve-grid${v === 0 ? " curve-zero" : ""}" x1="${m.l}" x2="${W - m.r}" y1="${y(v)}" y2="${y(v)}"/>` +
      `<text class="curve-axis" x="${m.l - 8}" y="${y(v) + 4}" text-anchor="end">${v > 0 ? "+" : ""}${v}R</text>`).join("");
    const xTicks = niceTicks(0, totals.length - 1, Math.min(6, totals.length - 1)).filter((i) => Number.isInteger(i) && i > 0 && x(i) - m.l > 64);
    const xAxis = xTicks.map((i) => `<text class="curve-axis" x="${x(i)}" y="${H - 10}" text-anchor="middle">${i}</text>`).join("") +
      `<text class="curve-axis" x="${m.l}" y="${H - 10}" text-anchor="start">trade #</text>`;

    const path = totals.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
    const area = `${path}L${x(totals.length - 1).toFixed(1)},${y(0).toFixed(1)}L${x(0).toFixed(1)},${y(0).toFixed(1)}Z`;
    const showDots = pts.length <= 60;
    const dots = showDots ? pts.map((p, i) => `<circle class="curve-dot ${p.r > 0 ? "win" : "loss"}" cx="${x(i + 1)}" cy="${y(p.total_r)}" r="4"/>`).join("") : "";
    let tail = "";
    if (withOpen != null) {
      tail = `<path class="curve-open" d="M${x(totals.length - 1)},${y(last)}L${x(n)},${y(withOpen)}"/>` +
        `<circle class="curve-open-dot" cx="${x(n)}" cy="${y(withOpen)}" r="4"/>` +
        `<text class="curve-label muted" x="${x(n) + 8}" y="${y(withOpen)}">${esc(signed(withOpen))}<tspan x="${x(n) + 8}" dy="13">w/ open</tspan></text>`;
    }
    // Closed total sits on the side away from the dashed open tail (or to the right when there is none).
    const lastLabel = withOpen == null
      ? `<text class="curve-label" x="${x(n) + 8}" y="${y(last) + 4}">${esc(signed(last))}</text>`
      : `<text class="curve-label" x="${x(totals.length - 1) + 6}" y="${withOpen <= last ? y(last) - 10 : y(last) + 20}">${esc(signed(last))}</text>`;

    box.innerHTML = `<svg class="curve-svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="Running total of R over ${pts.length} closed trades, now ${esc(signed(last))}">
        ${grid}${xAxis}
        <path class="curve-area ${last >= 0 ? "pos" : "neg"}" d="${area}"/>
        <path class="curve-line" d="${path}"/>
        ${dots}${tail}${lastLabel}
        <line class="curve-cross" id="curveCross" x1="0" x2="0" y1="${m.t}" y2="${H - m.b}" style="display:none"/>
        <circle class="curve-hover-dot" id="curveHoverDot" r="5" style="display:none"/>
        <rect class="curve-hit" x="${m.l}" y="0" width="${W - m.l - m.r + 20}" height="${H}"/>
      </svg><div class="curve-tip" id="curveTip" style="display:none"></div>`;

    const svg = box.querySelector("svg");
    const cross = box.querySelector("#curveCross");
    const hdot = box.querySelector("#curveHoverDot");
    const tip = box.querySelector("#curveTip");
    const hide = () => { cross.style.display = hdot.style.display = tip.style.display = "none"; };
    const show = (clientX) => {
      const rect = svg.getBoundingClientRect();
      const px = clientX - rect.left;
      const i = Math.max(1, Math.min(n, Math.round(((px - m.l) / (W - m.l - m.r)) * n)));
      let cx, cy, html;
      if (i <= pts.length) {
        const p = pts[i - 1];
        cx = x(i); cy = y(p.total_r);
        html = `<div class="curve-tip-head"><strong>#${i} ${esc(p.symbol)}</strong> <span class="muted">${esc(String(p.tf).toUpperCase())}</span></div>
          <div>${esc(TRADE_STATUS_TAGS[p.status] ? TRADE_STATUS_TAGS[p.status][1] : p.status)} <span class="${p.r > 0 ? "pos" : "neg"}">${esc(signed(p.r))}</span></div>
          <div>Running total <strong>${esc(signed(p.total_r))}</strong></div>
          <div class="muted">Closed ${esc(fmtSignalTime(p.exit_time))}</div>`;
      } else {
        cx = x(n); cy = y(withOpen);
        html = `<div class="curve-tip-head"><strong>Now, counting open trades</strong></div>
          <div>${openTrades.length} open at <span class="${openR >= 0 ? "pos" : "neg"}">${esc(signed(Math.round(openR * 100) / 100))}</span></div>
          <div>Total if closed now <strong>${esc(signed(withOpen))}</strong></div>`;
      }
      cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.style.display = "";
      hdot.setAttribute("cx", cx); hdot.setAttribute("cy", cy); hdot.style.display = "";
      tip.innerHTML = html;
      tip.style.display = "";
      const tw = tip.offsetWidth;
      tip.style.left = `${cx + 12 + tw > W ? cx - 12 - tw : cx + 12}px`;
      tip.style.top = `${Math.max(4, Math.min(H - tip.offsetHeight - 4, cy - tip.offsetHeight / 2))}px`;
    };
    const hit = box.querySelector(".curve-hit");
    hit.addEventListener("mousemove", (e) => show(e.clientX));
    hit.addEventListener("mouseleave", hide);
    hit.addEventListener("touchstart", (e) => { if (e.touches[0]) show(e.touches[0].clientX); }, { passive: true });
    hit.addEventListener("touchmove", (e) => { if (e.touches[0]) show(e.touches[0].clientX); }, { passive: true });
  }

  function renderOutcomesView() {
    const out = state.summary && state.summary.signal_outcomes;
    const tv = state.summary && state.summary.trades;
    const countEl = document.getElementById("outcomesCount");
    const bentoEl = document.getElementById("outcomesBento");
    const tableEl = document.getElementById("outcomesTable");
    if (!bentoEl || !tableEl) return;

    const st = (tv && tv.stats) || {};
    if (countEl) countEl.textContent = String(st.total || 0);
    const signed = (v, unit) => (v == null ? "-" : `${v > 0 ? "+" : ""}${fmtNum(v)}${unit}`);
    const cards = [
      { label: "Open Trades", val: st.open ?? 0, tag: "LIVE", bg: "bg-cyan", cls: "", sub: `${st.pending ?? 0} pending entry · ${st.warning ?? 0} below breakout` },
      { label: "Win Rate", val: st.win_rate_pct != null ? `${fmtNum(st.win_rate_pct, 1)}%` : "-", tag: "CLOSED", bg: "bg-mint", cls: "pos", sub: `${st.closed ?? 0} closed · ${(st.by_status || {}).TARGET ?? 0} target / ${(st.by_status || {}).STOPPED ?? 0} stop / ${(st.by_status || {}).FAILED ?? 0} failed${(st.by_status || {}).EMA_EXIT ? ` / ${st.by_status.EMA_EXIT} 21 EMA` : ""}` },
      { label: "Avg R per Trade", val: signed(st.avg_r, "R"), tag: "AVG", bg: "bg-yellow", cls: Number(st.avg_r) >= 0 ? "pos" : "neg", sub: `Total ${signed(st.total_r, "R")} on closed trades` },
      { label: "Open P/L", val: signed(st.open_r, "R"), tag: "OPEN", bg: "bg-coral", cls: Number(st.open_r) >= 0 ? "pos" : "neg", sub: "Unrealized, summed over open trades" },
    ];
    bentoEl.innerHTML = cards
      .map(
        (c) => `
      <div class="bento-cell outcome-tile">
        <div class="bento-cell-top"><span class="bento-label">${esc(c.label)}</span><span class="bento-tag ${c.bg}">${esc(c.tag)}</span></div>
        <div class="bento-val ${c.cls}">${esc(c.val)}</div>
        <div class="bento-sub">${esc(c.sub || "")}</div>
      </div>`
      )
      .join("");

    const trades = tradeRows();
    const fn = (k) => (r) => (r[k] == null || r[k] === "" ? null : Number(r[k]));
    const fstr = (k) => (r) => String(r[k] ?? "");
    const statusOrder = { OPEN: 0, PENDING: 1, TARGET: 2, STOPPED: 3, FAILED: 4, EXPIRED: 5, EMA_EXIT: 5, SKIPPED: 6 };
    renderTable(
      "forwardTradesTable",
      "forward",
      trades,
      [
        {
          label: "Stock Name",
          render: (r) => {
            const s = esc(r.symbol);
            const on = state.starred.has(String(r.symbol).toUpperCase());
            return `<span class="sym-cell"><button type="button" class="star-btn${on ? " starred" : ""}" data-star="${s}" aria-pressed="${on ? "true" : "false"}" aria-label="Star ${s}">${on ? "&#9733;" : "&#9734;"}</button><strong>${s}</strong>${earningsBadgeHtml(r.earnings_next)}${buyButtonHtml(r)}</span>`;
          },
          sort: fstr("symbol"),
        },
        { label: "TF", render: (r) => esc(tradeTfLabel(r)), sort: fstr("trigger_tf") },
        { label: "Triggered", render: (r) => esc(fmtSignalTime(r.trigger_ts)), sort: fstr("trigger_close_et") },
        { label: "Breakout", render: (r) => fmtNum(r.breakout_level), sort: fn("breakout_level") },
        { label: "Entry", render: (r) => (r.entry_price != null ? `${fmtNum(r.entry_price)}<div class="cell-sub">${esc(fmtSignalTime(r.entry_time))}</div>` : '<span class="muted-dash">next bar open</span>'), sort: fn("entry_price") },
        { label: "Stop", render: (r) => fmtNum(r.stop), sort: fn("stop") },
        { label: "Target", render: tradeTargetHtml, sort: fn("target") },
        { label: "Last / Exit", render: (r) => fmtNum(r.last_or_exit), sort: fn("last_or_exit") },
        { label: "R", render: (r) => fmtR(r.r_multiple), sort: fn("r_multiple") },
        { label: "Best R", render: (r) => fmtR(r.mfe_r), sort: fn("mfe_r") },
        { label: "Status", render: fmtTradeStatus, sort: (r) => statusOrder[r.status] ?? 9 },
      ],
      "No triggered trades match this filter",
      "Breakouts become trades automatically. Try ALL timeframes or All statuses."
    );
    renderMobileCards("forwardTradesMobileCards", "forward", state.renderedRows.forward, "No triggered trades", "Try ALL timeframes or All statuses.");

    renderRunningTotal(tv);
    renderBreakdownTable(st.breakdowns || {});

    if (!out || !out.evaluated_signals) {
      tableEl.innerHTML = '<tbody><tr><td class="empty-row"><div class="empty-state-box">Waiting for logged signals to gain forward bars.</div></td></tr></tbody>';
      return;
    }
    const tfRows = Object.entries(out.by_timeframe || {});
    if (!tfRows.length) {
      tableEl.innerHTML = '<tbody><tr><td class="empty-row"><div class="empty-state-box">Waiting for logged signals to gain forward bars.</div></td></tr></tbody>';
      return;
    }
    const fmtHz = (hz) => (hz ? `${fmtNum(hz.win_rate_pct, 1)}% (${hz.avg_ret_pct > 0 ? "+" : ""}${fmtNum(hz.avg_ret_pct)}%)` : "-");
    const thead = "<thead><tr><th>Timeframe</th><th>Signals</th><th>+1b Hit (Avg)</th><th>+3b Hit (Avg)</th><th>+5b Hit (Avg)</th><th>+10b Hit (Avg)</th><th>10b Avg MaxDD</th></tr></thead>";
    const tbody = tfRows
      .map(([tf, obj]) => {
        const h = obj.horizons || {};
        return `<tr>
          <td><strong>${esc(tf.toUpperCase())}</strong></td>
          <td>${esc(obj.count)}</td>
          <td>${esc(fmtHz(h["1b"]))}</td>
          <td>${esc(fmtHz(h["3b"]))}</td>
          <td>${esc(fmtHz(h["5b"]))}</td>
          <td>${esc(fmtHz(h["10b"]))}</td>
          <td class="neg">${obj.avg_mdd_10b_pct != null ? `${fmtNum(obj.avg_mdd_10b_pct)}%` : "-"}</td>
        </tr>`;
      })
      .join("");
    tableEl.innerHTML = `${thead}<tbody>${tbody}</tbody>`;
  }

  function renderSignalsLog() {
    const raw = (state.summary && state.summary.recent_signals) || [];
    const rows = dedupeSignals(raw);
    state.renderedRows.signals = rows;
    const countEl = document.getElementById("signalsCount");
    countEl.textContent = String(rows.length);
    const removed = raw.length - rows.length;
    countEl.title = removed > 0 ? `${removed} duplicate rows hidden` : "";

    const table = document.getElementById("signalsTable");
    if (!rows.length) {
      table.innerHTML = '<tbody><tr><td class="empty-row"><div class="empty-state-box"><strong>No historical triggered signals recorded yet</strong><div>Confirmed breakouts from the site&rsquo;s hourly scans appear here automatically.</div></div></td></tr></tbody>';
      renderMobileCards("signalsMobileCards", "signals", [], "No historical triggered signals", "Signals log updates during scans.");
      return;
    }
    const keySet = new Set();
    rows.forEach((r) => Object.keys(r || {}).forEach((k) => keySet.add(k)));
    const headers = Array.from(keySet).slice(0, 8);
    const thead = `<thead><tr>${headers.map((h) => `<th>${esc(SIGNAL_LABELS[h] || h)}</th>`).join("")}</tr></thead>`;
    const tbody = rows
      .map((r) => `<tr data-symbol="${esc(r.symbol || "")}" data-tf="${esc(String(r.timeframe || state.tf).toLowerCase())}" tabindex="0">${headers.map((h) => `<td>${fmtSignalCell(h, r[h])}</td>`).join("")}</tr>`)
      .join("");
    table.innerHTML = `${thead}<tbody>${tbody}</tbody>`;
    table.querySelectorAll("tbody tr[data-symbol]").forEach((tr) => {
      const open = () => {
        const sym = tr.getAttribute("data-symbol");
        if (!sym) return;
        state.activeTableKey = "signals";
        selectSymbol(sym, tr.getAttribute("data-tf") || state.tf, true);
      };
      tr.addEventListener("click", open);
      tr.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          open();
        }
      });
    });
    renderMobileCards("signalsMobileCards", "signals", rows, "", "");
  }

  // ---- CSV & Copy Export ----
  function exportTableCsv(key) {
    const rows = state.renderedRows[key] || [];
    if (!rows.length) {
      announce(`No ${key} rows to export`);
      return;
    }
    const sigKeys = new Set();
    if (key === "signals") rows.forEach((r) => Object.keys(r || {}).forEach((k) => sigKeys.add(k)));
    const cols = key === "signals"
      ? Array.from(sigKeys)
      : key === "forward"
      ? ["symbol", "status", "trigger_tf", "timeframes", "trigger_ts", "signal_close", "breakout_level", "stop", "entry_time", "entry_price", "risk_pct", "target", "last_price", "exit_time", "exit_price", "exit_reason", "r_multiple", "pct_return", "mfe_r", "mae_r", "sessions_held", "below_breakout", "exit_rule", "ema21", "below_ema", "readiness_score", "rvol_ratio", "coil_tag", "sector", "universe"]
      : ["symbol", "universe", "sector", "timeframe", "status_label", "close", "pct_change", "breakout_level", "stop", "target_2r", "target_3r", "risk_pct", "rsi14", "rs_spy_pct", "dist_to_breakout_pct", "coil_width_pct", "coil_dry_vol", "rvol_ratio", "readiness_score", "confluence", "setup"];
    const escapeCsv = (v) => {
      const s = String(Array.isArray(v) ? v.join(";") : (v ?? ""));
      return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
    };
    const lines = [cols.join(","), ...rows.map((r) => cols.map((c) => escapeCsv(r[c])).join(","))];
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `tightcoil_${key}_${state.tf}.csv`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    announce(`Downloaded ${rows.length} ${key} rows as CSV`);
  }

  async function copyTableSymbols(key, btnEl) {
    const rows = state.renderedRows[key] || [];
    const seen = new Set();
    const list = [];
    for (const r of rows) {
      const sym = String(r.symbol || "").trim().toUpperCase();
      if (!sym || seen.has(sym)) continue;
      seen.add(sym);
      list.push(sym);
    }
    if (!list.length) {
      announce("No symbols to copy");
      return;
    }
    const text = list.join(",");
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      if (btnEl) {
        const orig = btnEl.textContent;
        btnEl.textContent = `Copied ${list.length}`;
        setTimeout(() => { btnEl.textContent = orig; }, 1600);
      }
      announce(`Copied ${list.length} TradingView symbols`);
    } catch (e) {
      announce("Could not access clipboard");
    }
  }

  // ---- Chart & Mobile Full-Screen Panel ----
  function destroyChart() {
    if (state.resizeObserver) {
      state.resizeObserver.disconnect();
      state.resizeObserver = null;
    }
    if (state.tvChart) {
      state.tvChart.remove();
      state.tvChart = null;
    }
  }

  function resizeActiveChart() {
    const container = document.getElementById("tvChart");
    if (state.tvChart && container && container.clientWidth > 0) {
      state.tvChart.applyOptions({
        width: container.clientWidth,
        height: container.clientHeight || 440,
      });
    }
  }

  function openChartDrawer() {
    const sec = document.getElementById("chartInspectorSection");
    if (!sec) return;
    const alreadyOpen = sec.classList.contains("inspector-drawer-open");
    sec.classList.add("inspector-drawer-open");
    document.getElementById("chartDrawerBackdrop")?.classList.remove("hidden");
    document.body.style.overflow = "hidden";
    if (!alreadyOpen && (!history.state || !history.state.chartDrawer)) {
      history.pushState({ chartDrawer: true }, "");
    }
    requestAnimationFrame(resizeActiveChart);
  }

  function closeChartDrawer(fromPopstate) {
    const sec = document.getElementById("chartInspectorSection");
    if (!sec || !sec.classList.contains("inspector-drawer-open")) return;
    sec.classList.remove("inspector-drawer-open");
    document.getElementById("chartDrawerBackdrop")?.classList.add("hidden");
    document.body.style.overflow = "";
    if (!fromPopstate && history.state && history.state.chartDrawer) {
      history.back();
    }
    requestAnimationFrame(resizeActiveChart);
  }

  async function selectSymbol(symbol, preferredTf, userInitiated) {
    state.selectedSymbol = symbol;
    if (preferredTf) state.chartTf = preferredTf;
    syncUrlState();
    renderTablesHighlight();
    if (userInitiated) openChartDrawer();

    let payload = state.chartDataCache.get(symbol);
    if (!payload) {
      document.getElementById("chartTitle").textContent = symbol;
      document.getElementById("chartSubtitle").textContent = "Fetching chart bars and overlays...";
      const chartBox = document.getElementById("tvChart");
      destroyChart();
      if (chartBox) chartBox.innerHTML = '<div class="skeleton skeleton-chart"></div>';
      try {
        const resp = await fetch(`data/charts/${safeFilename(symbol)}.json`, { cache: "no-store" });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        payload = await resp.json();
        state.chartDataCache.set(symbol, payload);
      } catch (err) {
        document.getElementById("chartTitle").textContent = symbol;
        document.getElementById("chartSubtitle").textContent = `Chart data unavailable (${err.message})`;
        if (chartBox) {
          chartBox.innerHTML = `<div class="empty-state-box" style="margin:24px;">Chart payload unavailable (${esc(err.message)})</div>`;
        }
        return;
      }
    }

    if (!payload.timeframes[state.chartTf]) {
      const available = Object.keys(payload.timeframes || {});
      if (available.length) state.chartTf = available[0];
    }

    updateChartTfButtons(payload);
    renderChart(payload);
    if (userInitiated) announce(`Loaded ${symbol} chart on ${state.chartTf.toUpperCase()}`);
  }

  function renderTablesHighlight() {
    document.querySelectorAll(".data-table tbody tr[data-symbol], .m-card[data-symbol]").forEach((el) => {
      const on = el.getAttribute("data-symbol") === state.selectedSymbol;
      el.classList.toggle("selected", on);
      if (el.tagName === "TR") {
        if (on) el.setAttribute("aria-current", "true");
        else el.removeAttribute("aria-current");
      }
    });
  }

  function updateChartTfButtons(payload) {
    document.querySelectorAll("#chartTfTabs .seg-btn").forEach((btn) => {
      const ctf = btn.getAttribute("data-ctf");
      btn.classList.toggle("active", ctf === state.chartTf);
      btn.disabled = !(payload.timeframes && payload.timeframes[ctf]);
    });
  }

  function renderChart(payload) {
    const tfData = (payload.timeframes || {})[state.chartTf];
    const container = document.getElementById("tvChart");
    destroyChart();

    if (!tfData || !tfData.candles || !tfData.candles.length) {
      document.getElementById("chartTitle").innerHTML = `${esc(payload.symbol)} &middot; ${esc(state.chartTf.toUpperCase())}`;
      document.getElementById("chartSubtitle").textContent = "No candle data available for this timeframe";
      if (container) {
        container.innerHTML = `<div class="empty-state-box" style="margin:24px;"><strong>No data for this timeframe</strong><div>Select another Chart timeframe above.</div></div>`;
      }
      renderMetricsAndChecklist(null, null);
      return;
    }

    const pal = getChartPalette();
    const ev = tfData.eval;
    document.getElementById("chartTitle").innerHTML = `${esc(payload.symbol)} &middot; ${esc(state.chartTf.toUpperCase())} ${univBadge(payload.universe)}`;
    document.getElementById("chartSubtitle").textContent = ev
      ? `${ev.passed_required ? "BREAKOUT" : ev.is_coiling_watchlist ? "WATCHLIST" : "NEAR MISS"} | ${ev.status_label || ev.status} | Ready ${ev.readiness_score}/4 | Coil ${ev.coil_tag}`
      : `Updated ${payload.generated_at_et}`;

    container.innerHTML = "";
    const chart = LightweightCharts.createChart(container, {
      width: container.clientWidth || 640,
      height: container.clientHeight || 440,
      layout: {
        background: { color: pal.bg },
        textColor: pal.text,
      },
      grid: {
        vertLines: { color: pal.grid },
        horzLines: { color: pal.grid },
      },
      timeScale: {
        borderColor: pal.border,
        timeVisible: state.chartTf !== "1d" && state.chartTf !== "1w",
        secondsVisible: false,
      },
      rightPriceScale: { borderColor: pal.border },
      crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    });
    state.tvChart = chart;

    if (typeof ResizeObserver === "function") {
      state.resizeObserver = new ResizeObserver((entries) => {
        if (!state.tvChart || !entries.length) return;
        const w = Math.floor(entries[0].contentRect.width);
        if (w > 0) state.tvChart.applyOptions({ width: w });
      });
      state.resizeObserver.observe(container);
    }

    const shotBtn = document.getElementById("shotBtn");
    if (shotBtn) {
      shotBtn.disabled = typeof chart.takeScreenshot !== "function";
    }

    const candleSeries = chart.addCandlestickSeries({
      upColor: pal.up,
      downColor: pal.down,
      borderVisible: false,
      wickUpColor: pal.up,
      wickDownColor: pal.down,
    });
    candleSeries.setData(
      tfData.candles.map((c) => ({
        time: c.time,
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
      }))
    );

    const showRsi = Boolean(document.getElementById("showRsi")?.checked && tfData.rsi14 && tfData.rsi14.length);

    if (showRsi) {
      candleSeries.priceScale().applyOptions({ scaleMargins: { top: 0.05, bottom: 0.36 } });
    }

    const volSeries = chart.addHistogramSeries({
      priceFormat: { type: "volume" },
      priceScaleId: "",
      scaleMargins: showRsi ? { top: 0.66, bottom: 0.21 } : { top: 0.8, bottom: 0 },
    });
    volSeries.setData(
      tfData.candles.map((c) => ({
        time: c.time,
        value: c.volume,
        color: c.close >= c.open ? pal.upVol : pal.downVol,
      }))
    );

    if (showRsi) {
      const rsiSeries = chart.addLineSeries({
        color: pal.ema200,
        lineWidth: 1.5,
        priceScaleId: "rsi",
        priceLineVisible: false,
        lastValueVisible: true,
        title: "RSI(14)",
      });
      chart.priceScale("rsi").applyOptions({
        scaleMargins: { top: 0.82, bottom: 0.02 },
        borderColor: pal.border,
      });
      rsiSeries.setData(tfData.rsi14);
      [70, 50, 30].forEach((lvl) => {
        rsiSeries.createPriceLine({
          price: lvl,
          color: pal.border,
          lineWidth: 1,
          lineStyle: LightweightCharts.LineStyle.Dotted,
          axisLabelVisible: false,
        });
      });
    }

    if (document.getElementById("showEmas").checked) {
      const emaSpecs = [
        ["ema9", pal.ema9, "EMA 9"],
        ["ema21", pal.ema21, "EMA 21"],
        ["ema50", pal.ema50, "EMA 50"],
        ["ema200", pal.ema200, "EMA 200"],
      ];
      for (const [key, color, title] of emaSpecs) {
        if (tfData[key] && tfData[key].length) {
          const line = chart.addLineSeries({
            color,
            lineWidth: 1.5,
            priceLineVisible: false,
            lastValueVisible: false,
            title,
          });
          line.setData(tfData[key]);
        }
      }
    }

    if (document.getElementById("showLevels").checked && ev) {
      if (Number.isFinite(Number(ev.breakout_level))) {
        candleSeries.createPriceLine({
          price: ev.breakout_level,
          color: pal.trigger,
          lineWidth: 2,
          lineStyle: LightweightCharts.LineStyle.Dashed,
          axisLabelVisible: true,
          title: "Breakout",
        });
      }
      if (Number.isFinite(Number(ev.stop))) {
        candleSeries.createPriceLine({
          price: ev.stop,
          color: pal.stop,
          lineWidth: 1,
          lineStyle: LightweightCharts.LineStyle.Dotted,
          axisLabelVisible: true,
          title: "Stop",
        });
      }
    }

    if (document.getElementById("showTargets")?.checked && ev) {
      if (Number.isFinite(Number(ev.target_2r))) {
        candleSeries.createPriceLine({
          price: ev.target_2r,
          color: pal.up,
          lineWidth: 1.5,
          lineStyle: LightweightCharts.LineStyle.Dashed,
          axisLabelVisible: true,
          title: "2R",
        });
      }
      if (Number.isFinite(Number(ev.target_3r))) {
        candleSeries.createPriceLine({
          price: ev.target_3r,
          color: pal.ema50,
          lineWidth: 1,
          lineStyle: LightweightCharts.LineStyle.Dotted,
          axisLabelVisible: true,
          title: "3R",
        });
      }
    }

    if (document.getElementById("showCoil").checked) {
      if (tfData.wedge && tfData.wedge.upper && tfData.wedge.lower) {
        const uLine = chart.addLineSeries({ color: pal.coil, lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
        const lLine = chart.addLineSeries({ color: pal.coil, lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
        uLine.setData(tfData.wedge.upper);
        lLine.setData(tfData.wedge.lower);
      } else if (tfData.coil_box) {
        const b = tfData.coil_box;
        if (b.start_time !== b.end_time) {
          const topLine = chart.addLineSeries({ color: pal.coil, lineWidth: 1.5, lineStyle: LightweightCharts.LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false });
          const botLine = chart.addLineSeries({ color: pal.coil, lineWidth: 1.5, lineStyle: LightweightCharts.LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false });
          topLine.setData([{ time: b.start_time, value: b.high }, { time: b.end_time, value: b.high }]);
          botLine.setData([{ time: b.start_time, value: b.low }, { time: b.end_time, value: b.low }]);
        }
      }
    }

    if (document.getElementById("showPivots").checked && tfData.pivots) {
      const piv = tfData.pivots;
      const modeChar = (piv.mode && String(piv.mode)[0]) || "P";
      const pSpecs = [
        ["R2", pal.pivotR2],
        ["R1", pal.pivotR1],
        ["P", pal.pivotP],
        ["S1", pal.pivotS1],
        ["S2", pal.pivotS2],
      ];
      for (const [k, color] of pSpecs) {
        if (piv[k] != null && Number.isFinite(Number(piv[k]))) {
          candleSeries.createPriceLine({
            price: piv[k],
            color,
            lineWidth: 1,
            lineStyle: LightweightCharts.LineStyle.SparseDotted,
            axisLabelVisible: true,
            title: `${modeChar} ${k}`,
          });
        }
      }
    }

    chart.timeScale().fitContent();
    renderMetricsAndChecklist(ev, tfData.candles[tfData.candles.length - 1]);
  }

  function renderMetricsAndChecklist(ev, lastBar) {
    const metricsEl = document.getElementById("chartMetrics");
    const listEl = document.getElementById("ruleChecklist");
    const sumEl = document.getElementById("checklistSummary");
    if (!ev) {
      metricsEl.innerHTML = lastBar
        ? `<div class="metric-box">Last Close<strong>${fmtNum(lastBar.close)}</strong></div>`
        : "";
      if (sumEl) sumEl.textContent = "";
      listEl.innerHTML = '<div class="empty-state-box">No rule checklist attached for this bar.</div>';
      updatePositionSizeHelper(null);
      return;
    }

    const boxes = [
      ["Close", fmtNum(ev.close)],
      ["Breakout", fmtNum(ev.breakout_level)],
      ["Stop", fmtNum(ev.stop)],
      ["2R Target", fmtNum(ev.target_2r)],
      ["Risk%", Number.isFinite(Number(ev.risk_pct)) ? `${fmtNum(ev.risk_pct)}%` : "-"],
      ["CoilW%", `${fmtNum(ev.coil_width_pct)}% (${ev.coil_bars ?? "-"}b)`],
      ["RSI(14)", fmtNum(ev.rsi14, 1)],
      ["RS SPY", ev.rs_spy_pct != null ? `${ev.rs_spy_pct > 0 ? "+" : ""}${fmtNum(ev.rs_spy_pct)}%` : "-"],
      ["52W High%", ev.pct_from_52w_high != null ? `${fmtNum(ev.pct_from_52w_high)}%` : "-"],
      ["Ready", `${ev.readiness_score ?? 0}/4`],
      ["DryVol", ev.coil_dry_vol ? "Yes" : "No"],
      ["Confluence", ev.confluence || "-"],
      ["Sector", ev.sector || "-"],
    ];
    metricsEl.innerHTML = boxes
      .map(([k, v]) => `<div class="metric-box">${esc(k)}<strong>${esc(v)}</strong></div>`)
      .join("");

    const failed = new Set(ev.failed_rules || []);
    const entries = Object.entries(ev.rule_details || {});
    const reqRules = (ev.timeframe === "1d" || ev.timeframe === "1w")
      ? ["trend", "emas_rising", "breakout", "fresh_breakout", "not_extended", "strong_close"]
      : ["trend", "emas_rising", "breakout", "fresh_breakout", "not_extended", "strong_close", "coil_range", "coil_contraction"];
    const reqPassed = reqRules.filter((r) => !failed.has(r)).length;
    if (sumEl) {
      sumEl.textContent = `${reqPassed} of ${reqRules.length} required rules passed · Ready ${ev.readiness_score ?? 0}/4`;
    }

    if (!entries.length) {
      listEl.innerHTML = '<div class="empty-state-box">No individual rules recorded.</div>';
    } else {
      const readyRuleIds = new Set(["coil_range", "coil_contraction"]);
      listEl.innerHTML = entries
        .map(([name, detail]) => {
          const text = String(detail ?? "");
          const m = text.match(/^\s*(PASS|FAIL|WARN(?:\s*\(optional\))?)\b\s*/i);
          const tagWord = m ? m[1].toUpperCase() : "";
          const body = m ? text.slice(m[0].length) : text;
          let cls = "rule-pass";
          let label = "PASS";
          if (failed.has(name) || tagWord === "FAIL") {
            cls = "rule-fail";
            label = "FAIL";
          } else if (tagWord.startsWith("WARN")) {
            cls = "rule-warn";
            label = "WARN";
          }
          const readyNote = readyRuleIds.has(name) ? '<span class="ready-badge">Ready rule</span>' : "";
          return `<div class="rule-item ${cls}"><div class="rule-top"><strong>${label} &middot; ${esc(humanRule(name))}</strong>${readyNote}</div><div>${esc(body)}</div></div>`;
        })
        .join("");
    }
    updatePositionSizeHelper(ev);
  }

  // ---- Position Size Helper ----
  function loadPosInputs() {
    try {
      const raw = JSON.parse(localStorage.getItem(POS_STORAGE_KEY) || "{}");
      const cap = document.getElementById("posCapital");
      const rsk = document.getElementById("posRiskPct");
      if (cap && raw.capital) cap.value = raw.capital;
      if (rsk && raw.riskPct) rsk.value = raw.riskPct;
    } catch (e) {}
  }

  function savePosInputs() {
    try {
      const cap = document.getElementById("posCapital")?.value || "100000";
      const rsk = document.getElementById("posRiskPct")?.value || "1.0";
      localStorage.setItem(POS_STORAGE_KEY, JSON.stringify({ capital: cap, riskPct: rsk }));
    } catch (e) {}
  }

  function updatePositionSizeHelper(evOpt) {
    const outEl = document.getElementById("posOutput");
    if (!outEl) return;
    let ev = evOpt;
    if (ev === undefined && state.selectedSymbol) {
      const payload = state.chartDataCache.get(state.selectedSymbol);
      ev = payload?.timeframes?.[state.chartTf]?.eval || null;
    }
    if (!ev) {
      outEl.textContent = "Select a stock to calculate quantity.";
      return;
    }
    const capital = Number(document.getElementById("posCapital")?.value);
    const riskPct = Number(document.getElementById("posRiskPct")?.value);
    const entry = Number(ev.passed_required ? ev.close : ev.breakout_level);
    const stop = Number(ev.stop);
    const perShare = entry - stop;

    if (!Number.isFinite(capital) || !Number.isFinite(riskPct) || capital <= 0 || riskPct <= 0 || !Number.isFinite(perShare) || perShare <= 0) {
      outEl.textContent = "Invalid entry/stop or inputs for sizing.";
      return;
    }
    const riskAmt = capital * (riskPct / 100);
    const qty = Math.floor(riskAmt / perShare);
    const posVal = qty * entry;
    outEl.innerHTML = `<strong>Qty: ${qty} shares</strong> &middot; Entry ${fmtNum(entry)} / Stop ${fmtNum(stop)}<br/>Position: &#8377;${Math.round(posVal).toLocaleString("en-IN")} &middot; Risk: &#8377;${Math.round(qty * perShare).toLocaleString("en-IN")}`;
  }

  // ---- Browser Notifications ----
  function syncNotifyBtn() {
    const btn = document.getElementById("notifyToggle");
    const lbl = document.getElementById("notifyLabel");
    if (!btn || !lbl) return;
    btn.setAttribute("aria-pressed", state.notifyEnabled ? "true" : "false");
    lbl.textContent = state.notifyEnabled ? "Notify: On" : "Notify: Off";
  }

  async function toggleBrowserNotify() {
    if (state.notifyEnabled) {
      state.notifyEnabled = false;
      try { localStorage.setItem(NOTIFY_STORAGE_KEY, "off"); } catch (e) {}
      syncNotifyBtn();
      announce("Browser notifications turned off");
      return;
    }
    if (typeof Notification === "undefined") {
      announce("Browser notifications are not supported here");
      return;
    }
    let perm = Notification.permission;
    if (perm === "default") {
      perm = await Notification.requestPermission();
    }
    if (perm !== "granted") {
      announce("Notification permission was not granted");
      return;
    }
    state.notifyEnabled = true;
    try { localStorage.setItem(NOTIFY_STORAGE_KEY, "on"); } catch (e) {}
    syncNotifyBtn();
    checkBreakoutNotifications(false);
    announce("Browser alerts enabled for new breakouts");
  }

  function checkBreakoutNotifications(fireAlerts) {
    if (!state.summary) return;
    const currentKeys = [];
    const rowsByKey = new Map();
    for (const [tf, obj] of Object.entries(state.summary.results || {})) {
      for (const r of (obj.breakouts || [])) {
        const k = `${tf}|${r.symbol}|${r.timestamp}`;
        currentKeys.push(k);
        rowsByKey.set(k, r);
      }
    }
    let prev = [];
    try { prev = JSON.parse(localStorage.getItem(SEEN_BK_KEY) || "[]"); } catch (e) {}
    const prevSet = new Set(prev);
    const fresh = currentKeys.filter((k) => !prevSet.has(k));
    try { localStorage.setItem(SEEN_BK_KEY, JSON.stringify(currentKeys)); } catch (e) {}

    if (fireAlerts && state.notifyEnabled && prev.length && fresh.length && typeof Notification !== "undefined" && Notification.permission === "granted") {
      const sample = fresh.slice(0, 3).map((k) => {
        const r = rowsByKey.get(k);
        return `${r.symbol} (${String(r.timeframe).toUpperCase()}) @ ${fmtNum(r.close)}`;
      }).join(", ");
      new Notification(`Tight-Coil: ${fresh.length} new breakout(s)`, { body: sample });
    }
    checkTradeNotifications(fireAlerts);
  }

  // Alert on trade events: a failed breakout, a stop or target hit, or an open trade slipping below its breakout.
  function checkTradeNotifications(fireAlerts) {
    checkPositionNotifications(fireAlerts);
    const items = (state.summary && state.summary.trades && state.summary.trades.items) || [];
    const events = new Map();
    const pbs = (state.summary && state.summary.pullbacks) || {};
    for (const [list, label] of [[pbs.setups || [], "volume pullback"], [pbs.base_setups || [], "base pullback"], [pbs.base2_setups || [], "base pullback v2"], [pbs.cup_setups || [], "cup base"]]) {
      for (const r of list) {
        if (r.below_stop) continue;
        if (r.status === "TRIGGERED") events.set(`PB|${r.symbol}|${r.trigger_date}|T`, { symbol: r.symbol, _pb: `${label} triggered at ${fmtNum(r.entry)}` });
        else if (r.status === "IN_ZONE") events.set(`PB|${r.symbol}|${r.high_date || r.breakout_date}|Z`, { symbol: r.symbol, _pb: `${label} in the 9/21 EMA zone (buy at ${fmtNum(r.buy_level)})` });
        else if (r.status === "TOUCHING" && r.holding_above) events.set(`PB|${r.symbol}|${r.high_date}|T`, { symbol: r.symbol, _pb: `${label} touched the 21 EMA and is holding above ${fmtNum(r.buy_level)}: buy near the close if it holds` });
        else if (r.status === "BROKE_OUT") events.set(`PB|${r.symbol}|${r.breakout_date}|B`, { symbol: r.symbol, _pb: `${label} broke above its rim ${fmtNum(r.rim)}` });
      }
    }
    for (const t of items) {
      if (["FAILED", "STOPPED", "TARGET", "EMA_EXIT"].includes(t.status)) events.set(`${t.id}|${t.status}`, t);
      else if (t.status === "OPEN" && (t.below_breakout || t.below_ema)) events.set(`${t.id}|BELOW|${String(t.last_time || "").slice(0, 10)}`, t);
    }
    let prev = null;
    try { prev = JSON.parse(localStorage.getItem(SEEN_TRADE_KEY) || "null"); } catch (e) {}
    try { localStorage.setItem(SEEN_TRADE_KEY, JSON.stringify(Array.from(events.keys()))); } catch (e) {}
    if (!Array.isArray(prev)) return;
    const prevSet = new Set(prev);
    const fresh = Array.from(events.entries()).filter(([k]) => !prevSet.has(k)).map(([, t]) => t);
    if (!fireAlerts || !state.notifyEnabled || !fresh.length || typeof Notification === "undefined" || Notification.permission !== "granted") return;
    const words = { FAILED: "failed breakout", STOPPED: "stopped out", TARGET: "hit 2R target", EMA_EXIT: "closed below its EMA exit", OPEN: "back below breakout" };
    const word = (t) => (t.status === "OPEN" && t.below_ema ? `below ${trendWords(t).tf} ${trendWords(t).span} EMA` : words[t.status] || t.status);
    const body = fresh.slice(0, 4).map((t) => (t._pb ? `${t.symbol} ${t._pb}` : `${t.symbol} ${word(t)} (${fmtNum(t.r_multiple)}R)`)).join(", ");
    new Notification(`Tight-Coil: ${fresh.length} trade update(s)`, { body });
  }


  // ---- Pullback setups (summary.pullbacks): volume-event pullbacks and base pullbacks ----
  function renderPullbacks() {
    const pb = (state.summary && state.summary.pullbacks) || {};
    const fmtDay = (d) => (d ? fmtSignalTime(`${d} 00:00`) : "");
    const t1 = renderPullbackSection({
      prefix: "pullback",
      bentoId: "pullbacksBento",
      countId: "pullbacksCount",
      setups: pb.setups || [],
      tradesView: pb.trades || {},
      src: "pullbacks",
      levelLabel: "9 EMA",
      halfAt1R: true,
      exitText: "Half at +1R, rest close < 21 EMA",
      contextLabel: "Event",
      contextHtml: (r) => `${esc(fmtDay(r.event_date))}<div class="cell-sub">+${esc(fmtNum(r.event_gain_pct, 1))}% on ${esc(fmtNum(r.event_vol_x, 1))}x vol · mid ${esc(fmtNum(r.event_mid))}</div>`
        + (r.status === "TRIGGERED" ? "" : r.acc_ok
          ? `<div class="cell-sub pos" title="Down days in the pullback are on lighter volume than up days">Down-day vol lighter${r.down_up_vol != null ? ` (${esc(fmtNum(r.down_up_vol, 2))}x)` : ""}</div>`
          : `<div class="cell-sub neg" title="Down days are on heavier volume than up days: a touch now would not trigger">Down-day vol heavier${r.down_up_vol != null ? ` (${esc(fmtNum(r.down_up_vol, 2))}x)` : ""}</div>`),
      contextShort: (r) => `${esc(fmtDay(r.event_date))} +${esc(fmtNum(r.event_gain_pct, 1))}%`,
      contextSort: (r) => String(r.event_date ?? ""),
      emptyTitle: "No volume pullback setups right now",
      emptyHint: "Setups appear after a 2x volume up day of 8% or more, until price touches the 9 EMA, loses the event-day midpoint, or 20 sessions pass.",
    });
    const t2 = renderPullbackSection({
      prefix: "basePullback",
      bentoId: "basePullbacksBento",
      countId: "basePullbacksCount",
      setups: pb.base_setups || [],
      tradesView: pb.base_trades || {},
      src: "base_pullbacks",
      levelLabel: "21 EMA",
      hasZone: true,
      exitText: "2 closes < 50 EMA",
      contextLabel: "Base",
      contextHtml: (r) => `${esc(fmtNum(r.base_depth_pct, 0))}% deep, ${esc(fmtNum(r.base_weeks, 0))} wks${r.spread_pct != null ? ` <span class="tag ${r.spread_pct >= 2.4 ? "tag-confirmed" : "tag-warn"}" title="9 EMA vs 21 EMA ${r.status === "TRIGGERED" || r.entry_price != null ? "the day before the touch" : "today"}. A touch only counts when the 9 EMA is 2.4%+ above the 21 EMA the day before">9/21 ${r.spread_pct >= 0 ? "+" : ""}${esc(fmtNum(r.spread_pct, 1))}%</span>` : ""}<div class="cell-sub">Peak ${esc(fmtNum(r.base_peak))} · high ${esc(fmtNum(r.local_high))} ${esc(fmtDay(r.high_date))}</div>`,
      contextShort: (r) => `${esc(fmtNum(r.base_depth_pct, 0))}% / ${esc(fmtNum(r.base_weeks, 0))} wks`,
      contextSort: (r) => (r.base_depth_pct == null ? null : Number(r.base_depth_pct)),
      emptyTitle: "No base pullback setups right now",
      emptyHint: "Setups appear when a stock with ADR of 4%+ that built a 25-60% deep base makes a new 20-day high near the old peak.",
    });
    // Options-grade badge (call-options research): calm stock + strong reclaim (or 2 of 3), with a suggested call.
    function base2OptionsHtml(r) {
      if (r.options_grade) {
        const why = r.strong_reclaim ? "strong reclaim day" : "2 of 3: recent earnings gap / 25%+ base / 7%+ above 50 EMA";
        const earn = r.earnings_before_exit
          ? ` <span class="tag tag-warn" title="Earnings ${esc(r.earnings_next_date || "")}${r.earnings_next_est ? " (estimated date)" : ""} fall before the planned exit (${esc(r.call_sell_by || "")}). Research rule: don't open a call; if already in before +1R, close before the report">Earnings ${r.earnings_next_est ? "~" : ""}${esc(fmtDay(r.earnings_next_date))} before exit</span>`
          : r.earnings_checked ? "" : ` <span class="tag tag-tracking" title="No next earnings date was found for this stock. Check the next earnings date before buying a call: don't open one if earnings fall before the sell-by date.">Check earnings date</span>`;
        const plan = r.call_strike != null
          ? `<div class="cell-sub" title="Modelled suggestion, not a quote: a monthly call ~${esc(r.call_dte)} days out near 0.70 delta, priced with an estimated IV of ${esc(fmtNum(r.call_iv_est, 0))}%. Sell half when the stock reaches +1R; sell the rest if the call falls 30% from its best close, at the stock stop, or by ${esc(r.call_sell_by)} (21 days before expiry). Check the real chain for open interest and a tight bid-ask.">Call ~${esc(fmtNum(r.call_strike))} exp ${esc(fmtDay(r.call_expiry))} (&Delta;${esc(fmtNum(r.call_delta, 2))}, est. $${esc(fmtNum(r.call_premium_est))}) · sell by ${esc(fmtDay(r.call_sell_by))}</div>` : "";
        return ` <span class="tag tag-confirmed" title="Options-grade: the stock is calm (20-day volatility rank ${esc(fmtNum(r.rv_rank, 0))} of 100, below 67) and ${esc(why)}. Backtest: ~59-63% winners on modelled 60-day 0.70-delta calls. Not advice.">Options-grade</span>${earn}${plan}`;
      }
      if (r.options_grade === false) {
        const why = !r.rv_calm ? `volatility high (rank ${fmtNum(r.rv_rank, 0)})` : "reclaim not strong enough";
        return `<div class="cell-sub muted" title="Not options-grade: ${esc(why)}. Stock rules still apply.">Not for calls: ${esc(why)}</div>`;
      }
      if (r.rv_calm === false) {
        return `<div class="cell-sub muted" title="20-day volatility is in the top third of its 1-year range: calls are expensive and the setup did worse. A touch would not be options-grade.">Vol high (rank ${esc(fmtNum(r.rv_rank, 0))}): not for calls</div>`;
      }
      return "";
    }
    const t4 = renderPullbackSection({
      prefix: "base2Pullback",
      bentoId: "base2PullbacksBento",
      countId: "base2PullbacksCount",
      setups: pb.base2_setups || [],
      tradesView: pb.base2_trades || {},
      src: "base2_pullbacks",
      levelLabel: "21 EMA",
      hasZone: true,
      halfAt1R: true,
      exitText: "Half at +1R, rest close < 50 EMA",
      contextLabel: "Base",
      contextHtml: (r) => `${esc(fmtNum(r.base_depth_pct, 0))}% deep, ${esc(fmtNum(r.base_weeks, 0))} wks${base2OptionsHtml(r)}<div class="cell-sub">High ${esc(fmtNum(r.local_high))} ${esc(fmtDay(r.high_date))} · up/down vol ${esc(fmtNum(r.udr, 2))}</div>`,
      contextShort: (r) => `${esc(fmtNum(r.base_depth_pct, 0))}% / ${esc(fmtNum(r.base_weeks, 0))} wks${r.options_grade ? " · Options-grade" : ""}`,
      contextSort: (r) => (r.base_depth_pct == null ? null : Number(r.base_depth_pct)),
      emptyTitle: "No base pullback v2 setups right now",
      emptyHint: "Setups appear for 5 sessions after a base stock (ADR 4%+, buyers in control) makes a new high near its old peak.",
      tradeHint: "A trade opens at the close of a day that touched the 21 EMA and closed back above it.",
    });
    const t3 = renderPullbackSection({
      prefix: "cupPullback",
      bentoId: "cupPullbacksBento",
      countId: "cupPullbacksCount",
      setups: pb.cup_setups || [],
      tradesView: pb.cup_trades || {},
      src: "cup_pullbacks",
      levelLabel: "21 EMA",
      hasZone: true,
      hasRim: true,
      halfAt1R: true,
      exitText: "Half at +1R, rest close < 50 EMA",
      contextLabel: "Cup",
      contextHtml: (r) => `Rim ${esc(fmtNum(r.rim))} · ${esc(fmtNum(r.cup_depth_pct, 0))}% deep, ${esc(fmtNum(r.cup_weeks, 0))} wks${r.quiet ? ` <span class="tag tag-confirmed" title="Volume in the 10 sessions before the ${r.breakout_date ? "breakout" : "latest close"} was ${esc(fmtNum(r.pre_breakout_vol_x, 2))}x its 50-day average. In the backtest, cups that broke out after quiet volume won about 65-70% of the time (small sample)">Quiet before breakout</span>` : ""}<div class="cell-sub">Rim ${esc(fmtDay(r.rim_date))} · low ${esc(fmtNum(r.cup_low))} ${esc(fmtDay(r.cup_low_date))}${r.breakout_date ? ` · broke out ${esc(fmtDay(r.breakout_date))}` : ""}${r.rs_rank != null ? ` · RS ${esc(fmtNum(r.rs_rank, 0))}` : ""}</div>`,
      contextShort: (r) => `Rim ${esc(fmtNum(r.rim))} / ${esc(fmtNum(r.cup_depth_pct, 0))}%`,
      contextSort: (r) => (r.dist_to_rim_pct == null ? null : Number(r.dist_to_rim_pct)),
      emptyTitle: "No cup setups right now",
      emptyHint: "Setups appear when a strong stock (RS 70+, ADR 4%+) climbs back to the rim of a 25%+ deep cup in higher highs and higher lows.",
    });
    const tab = document.getElementById("pullbacksTabCount");
    if (tab) tab.textContent = t1 + t2 + t3 + t4 ? String(t1 + t2 + t3 + t4) : "";
  }

  // Renders one pullback section; returns how many setups triggered in the last 3 sessions.
  function renderPullbackSection(o) {
    const tv = o.tradesView;
    const items = tv.items || [];
    const st = tv.stats || {};
    const q = state.search.trim().toUpperCase();
    const matchQ = (r) => !q || String(r.symbol).toUpperCase().includes(q);
    const setups = o.setups.filter((r) => !r.below_stop && matchQ(r) && passesOptions(r.symbol)).map((r) => Object.assign({ timeframe: "1d" }, r));
    const trades = items.filter(matchQ).map((t) => Object.assign({}, t, { timeframe: "1d", _buy_src: o.src, last_or_exit: t.exit_price ?? t.last_price }));
    const triggered = setups.filter((r) => r.status === "TRIGGERED").length;
    const inZone = setups.filter((r) => r.status === "IN_ZONE").length;
    const countEl = document.getElementById(o.countId);
    if (countEl) countEl.textContent = String(setups.length);
    const bento = document.getElementById(o.bentoId);
    if (!bento) return triggered;
    const signedR = (v) => (v == null ? "-" : `${v > 0 ? "+" : ""}${fmtNum(v)}R`);
    const cards = [
      { label: "Setups", val: String(setups.length), tag: "WATCH", bg: "bg-cyan", cls: "", sub: o.hasRim
        ? `${triggered} triggered · ${setups.filter((r) => r.status === "BROKE_OUT" || r.status === "IN_ZONE").length} broke out · ${setups.filter((r) => r.status === "NEAR_RIM").length} near the rim`
        : `${triggered} triggered in the last 3 sessions${o.hasZone ? ` · ${inZone} in the zone` : ""}` },
      { label: "Open Trades", val: String(st.open ?? 0), tag: "OPEN", bg: "bg-yellow", cls: "", sub: st.open ? `Open R ${signedR(st.open_r)}` : "No open trades" },
      { label: "Win Rate", val: st.win_rate_pct != null ? `${fmtNum(st.win_rate_pct, 1)}%` : "-", tag: "CLOSED", bg: "bg-mint", cls: "", sub: `${st.closed ?? 0} closed · ${(st.by_status || {}).TARGET ?? 0} target / ${(st.by_status || {}).EMA_EXIT ?? 0} EMA exit / ${(st.by_status || {}).STOPPED ?? 0} stop / ${(st.by_status || {}).EXPIRED ?? 0} time` },
      { label: "Total R", val: signedR(st.total_r), tag: "R", bg: "bg-coral", cls: (st.total_r ?? 0) >= 0 ? "pos" : "neg", sub: st.avg_r != null ? `Average ${signedR(st.avg_r)} per trade` : "No closed trades yet" },
    ];
    bento.innerHTML = cards
      .map((c) => `
      <div class="bento-cell outcome-tile">
        <div class="bento-cell-top"><span class="bento-label">${esc(c.label)}</span><span class="bento-tag ${c.bg}">${esc(c.tag)}</span></div>
        <div class="bento-val ${c.cls}">${esc(c.val)}</div>
        <div class="bento-sub">${esc(c.sub || "")}</div>
      </div>`)
      .join("");

    const fn = (k) => (r) => (r[k] == null ? null : Number(r[k]));
    const fstr = (k) => (r) => String(r[k] ?? "");
    const statusHtml = (r) => r.status === "TRIGGERED"
      ? `<span class="tag tag-hit-target" title="Traded down to the ${esc(o.levelLabel)} on ${esc(r.trigger_date)}">Triggered ${esc(fmtSignalTime(`${r.trigger_date} 00:00`))}</span>`
      : r.status === "TOUCHING"
        ? (r.holding_above
          ? `<span class="tag tag-confirmed" title="Touched the ${esc(o.levelLabel)} today and is back above it: buy near the close if it still closes at or above ${esc(fmtNum(r.buy_level))}">Touching · holding above</span>`
          : `<span class="tag tag-warn" title="Touched the ${esc(o.levelLabel)} today but is below it: it triggers only if the day closes back at or above ${esc(fmtNum(r.buy_level))}">Touching · below EMA</span>`)
      : r.status === "IN_ZONE"
        ? `<span class="tag tag-warn" title="Price is between the 21 and 9 EMA: the buy level (${esc(o.levelLabel)}) is close">In zone</span>`
        : r.status === "NEAR_RIM"
          ? `<span class="tag tag-tracking" title="Cup found; waiting for a break above the rim (${esc(fmtNum(r.rim))}), then a pullback to the ${esc(o.levelLabel)}">Near rim ${esc(fmtNum(r.dist_to_rim_pct, 1))}%</span>`
          : r.status === "BROKE_OUT"
            ? `<span class="tag tag-confirmed" title="Broke above the rim on ${esc(r.breakout_date || "")}; waiting for the first pullback to the ${esc(o.levelLabel)}">Broke out</span>`
            : `<span class="tag tag-tracking" title="Waiting for a pullback to the ${esc(o.levelLabel)}">Watching</span>`;
    const statusRank = { TRIGGERED: 0, TOUCHING: 0.5, IN_ZONE: 1, BROKE_OUT: 2, WATCH: 3, NEAR_RIM: 4 };
    const stopHtml = (r) => fmtNum(r.stop) + (r.stop_kind === "gap_atr"
      ? '<div class="cell-sub" title="Gap-up: the event-day low is above the 9 EMA, so the stop is 1.5x ATR below the buy">1.5 ATR (gap-up)</div>' : "")
      + (r.lock_at != null
        ? (r.stop_locked
          ? `<div class="cell-sub pos" title="The trade reached ${esc(fmtNum(r.lock_at))} (1.5 ATR above the entry), so the stop moved up to lock in a small profit">Locked ${esc(fmtNum(r.lock_stop))}</div>`
          : `<div class="cell-sub" title="Once price reaches ${esc(fmtNum(r.lock_at))} (1.5 ATR above the entry), the stop moves up to ${esc(fmtNum(r.lock_stop))} from the next session">&rarr; ${esc(fmtNum(r.lock_stop))} at ${esc(fmtNum(r.lock_at))}</div>`)
        : "");
    const adrHtml = (r) => (r.adr_pct != null ? `${esc(fmtNum(r.adr_pct, 1))}%` : '<span class="muted-dash">&ndash;</span>');
    const exitHtml = (r) => (o.halfAt1R && r.target_1r != null
      ? `Half at ${esc(fmtNum(r.target_1r))}<div class="cell-sub">rest: close &lt; 50 EMA</div>`
      : o.exitText ? `<span class="muted">${esc(o.exitText)}</span>` : fmtNum(r.target_2r));
    const symHtml = (r) => `<span class="sym-cell"><strong>${esc(r.symbol)}</strong>${earningsBadgeHtml(earningsFor(r.symbol))}${optionsBadgeHtml(r.symbol)}</span><div class="cell-sub">${esc(r.sector || "")}</div>`;
    const buyAt = (r) => (r.status === "TRIGGERED" || r.status === "TOUCHING" ? `${fmtNum(r.entry)}<div class="cell-sub">${esc(o.levelLabel)} ${esc(fmtNum(r.buy_level))}</div>` : `${fmtNum(r.buy_level)}<div class="cell-sub">${esc(o.levelLabel)}</div>`);
    renderTable(
      `${o.prefix}SetupsTable`,
      `${o.prefix}_setups`,
      setups,
      [
        { label: "Stock Name", render: symHtml, sort: fstr("symbol") },
        { label: "Status", render: statusHtml, sort: (r) => statusRank[r.status] ?? 3 },
        { label: o.contextLabel, render: o.contextHtml, sort: o.contextSort },
        { label: "Buy At", render: buyAt, sort: fn("buy_level") },
        { label: "Last", render: (r) => fmtNum(r.last_close), sort: fn("last_close") },
        { label: "Dist%", render: (r) => fmtPct(r.dist_to_level_pct), sort: fn("dist_to_level_pct") },
        { label: "Stop", render: stopHtml, sort: fn("stop") },
        { label: "Risk%", render: (r) => `${fmtNum(r.risk_pct)}%`, sort: fn("risk_pct") },
        { label: "ADR%", render: adrHtml, sort: fn("adr_pct") },
        { label: o.exitText ? "Exit" : "2R Target", render: exitHtml, sort: fn("target_2r") },
        { label: "Days Left", render: (r) => (r.status === "TRIGGERED" ? '<span class="muted-dash">&ndash;</span>' : esc(String(r.sessions_left ?? "-"))), sort: fn("sessions_left") },
      ],
      o.emptyTitle,
      o.emptyHint
    );
    const sc = document.getElementById(`${o.prefix}SetupsCards`);
    if (sc) {
      sc.innerHTML = setups.length
        ? setups.map((r) => `
          <div class="m-card" data-symbol="${esc(r.symbol)}" data-tf="1d">
            <div class="m-card-top"><strong>${esc(r.symbol)}</strong><div>${statusHtml(r)}</div></div>
            <div class="m-card-grid">
              <div class="m-kv"><span>${esc(o.contextLabel)}</span>${o.contextShort(r)}</div>
              <div class="m-kv"><span>Buy at</span>${buyAt(r)}</div>
              <div class="m-kv"><span>Last / Dist</span>${fmtNum(r.last_close)} / ${fmtPct(r.dist_to_level_pct)}</div>
              <div class="m-kv"><span>Stop</span>${fmtNum(r.stop)} (${fmtNum(r.risk_pct)}%)${r.stop_kind === "gap_atr" ? " gap-up" : ""}</div>
              <div class="m-kv"><span>${o.exitText ? "Exit / ADR" : "2R Target / ADR"}</span>${exitHtml(r)} / ${adrHtml(r)}</div>
              <div class="m-kv"><span>Days left</span>${r.status === "TRIGGERED" ? "-" : esc(String(r.sessions_left ?? "-"))}</div>
            </div>
          </div>`).join("")
        : `<div class="empty-state-box"><strong>${esc(o.emptyTitle)}</strong></div>`;
      sc.querySelectorAll(".m-card[data-symbol]").forEach((el) => el.addEventListener("click", () => selectSymbol(el.getAttribute("data-symbol"), "1d", true)));
    }

    const statusOrder = { OPEN: 0, PENDING: 1, TARGET: 2, EMA_EXIT: 2, STOPPED: 3, EXPIRED: 4, SKIPPED: 5 };
    const tradeCtx = (r) => (o.src === "pullbacks"
      ? (r.event_date ? `${esc(fmtSignalTime(`${r.event_date} 00:00`))}<div class="cell-sub">+${esc(fmtNum(r.event_gain_pct, 1))}% · ${esc(fmtNum(r.event_vol_x, 1))}x vol</div>` : '<span class="muted-dash">&ndash;</span>')
      : (r.base_depth_pct != null ? `${esc(fmtNum(r.base_depth_pct, 0))}% deep, ${esc(fmtNum(r.base_weeks, 0))} wks` : '<span class="muted-dash">&ndash;</span>'));
    renderTable(
      `${o.prefix}TradesTable`,
      `${o.prefix}_trades`,
      trades,
      [
        { label: "Stock Name", render: (r) => `<span class="sym-cell"><strong>${esc(r.symbol)}</strong>${earningsBadgeHtml(r.earnings_next)}${buyButtonHtml(r, o.src)}</span>`, sort: fstr("symbol") },
        { label: o.contextLabel, render: tradeCtx, sort: o.src === "pullbacks" ? fstr("event_date") : fn("base_depth_pct") },
        { label: "Entry", render: (r) => (r.entry_price != null ? `${fmtNum(r.entry_price)}<div class="cell-sub">${esc(fmtSignalTime(r.entry_time))}</div>` : `<span class="muted-dash">at ${esc(o.levelLabel)} ${esc(fmtNum(r.entry_level))}</span>`), sort: fn("entry_price") },
        { label: "Stop", render: stopHtml, sort: fn("stop") },
        { label: o.exitText ? "Exit" : "2R Target", render: (r) => tradeTargetHtml(r) + (o.halfAt1R
          ? (r.partial_price != null
            ? `<div class="cell-sub pos" title="Half the position sold at +1R">Half sold ${esc(fmtNum(r.partial_price))}</div>`
            : r.entry_price != null && r.risk_per_share != null ? `<div class="cell-sub">Half at ${esc(fmtNum(r.entry_price + r.risk_per_share))}</div>` : "")
          : ""), sort: fn("target") },
        { label: "ADR%", render: adrHtml, sort: fn("adr_pct") },
        { label: "Last / Exit", render: (r) => fmtNum(r.last_or_exit), sort: fn("last_or_exit") },
        { label: "R", render: (r) => fmtR(r.r_multiple), sort: fn("r_multiple") },
        { label: "Best R", render: (r) => fmtR(r.mfe_r), sort: fn("mfe_r") },
        { label: "Status", render: fmtTradeStatus, sort: (r) => statusOrder[r.status] ?? 9 },
      ],
      "No trades yet",
      o.tradeHint || `A trade opens when a setup touches its ${o.levelLabel}, buying at that level.`
    );
    renderMobileCards(`${o.prefix}TradesCards`, "forward", trades, "No trades yet", `A trade opens when a setup touches its ${o.levelLabel}.`);
    return triggered;
  }


  // ---- Momentum watchlist (summary.momentum_watchlist): charts to review, no buy signals ----
  function renderMomentum() {
    if (!document.getElementById("momentumTable")) return;
    const q = state.search.trim().toUpperCase();
    const all = ((state.summary && state.summary.momentum_watchlist) || [])
      .filter((r) => universeMatch(r.universe, state.univ) && (!q || String(r.symbol).toUpperCase().includes(q))
        && (!state.starredOnly || state.starred.has(String(r.symbol).toUpperCase())));
    const rows = all.filter((r) => passesOptions(r.symbol)).map((r) => Object.assign({ timeframe: "1d" }, r));
    const tight = rows.filter((r) => r.status === "TIGHT").length;
    const hidden = all.length - rows.length;
    const localToggle = document.getElementById("momentumOptsToggle");
    if (localToggle) localToggle.checked = state.weeklyOptsOnly;
    document.getElementById("momentumCount").textContent = String(rows.length);
    document.getElementById("momentumSummary").textContent =
      `${tight} tight · ${rows.length - tight} tightening${hidden ? ` · ${hidden} hidden by the Weekly options filter` : ""}`;

    const dash = '<span class="muted-dash">&ndash;</span>';
    const num = (k) => (r) => (r[k] == null ? null : Number(r[k]));
    const pct = (k) => (r) => (r[k] == null ? dash : fmtPct(r[k]));
    const symHtml = (r) => {
      const s = esc(r.symbol);
      const on = state.starred.has(String(r.symbol).toUpperCase());
      return `<span class="sym-cell"><button type="button" class="star-btn${on ? " starred" : ""}" data-star="${s}" aria-pressed="${on ? "true" : "false"}" aria-label="Star ${s}">${on ? "&#9733;" : "&#9734;"}</button><strong>${s}</strong>${earningsBadgeHtml(r.earnings_next)}${optionsBadgeHtml(r.symbol)}</span>`;
    };
    const statusHtml = (r) => {
      const mark = (ok, text) => `${ok ? "Yes" : "No"}: ${text}`;
      const title = [mark(r.atr_falling, "ATR is lower than 5 sessions ago"), mark(r.ranges_shrinking, "last 3 daily ranges are smaller than the 10 before"),
        mark(r.tight_closes, "last 2 closes are within half an ATR")].join("; ");
      return r.status === "TIGHT"
        ? `<span class="tag tag-tight" title="${esc(title)}">Tight</span>`
        : `<span class="tag tag-tracking" title="${esc(title)}">Tightening</span>`;
    };
    const missing = (r) => (r.status === "TIGHT" ? "" : `<div class="cell-sub">${!r.atr_falling ? "ATR not falling" : !r.ranges_shrinking ? "ranges not shrinking" : "closes not tight"}</div>`);
    const MOVES = { GAP: "gap-up day", LEG: "in 5 days", DEMAND: "in 3 strong days" };
    const moveHtml = (r) => `+${esc(fmtNum(r.move_pct, 0))}% ${esc(MOVES[r.move] || "")}<div class="cell-sub">${esc(fmtSignalTime(`${r.move_date} 00:00`))}</div>`;
    const rangeHtml = (r) => (r.range_x == null ? dash : `<span title="Average range of the last 3 days compared with the 10 days before">${esc(fmtNum(r.range_x))}x</span>`);
    const title = hidden && !rows.length ? "All matches are hidden by the Weekly options filter" : "No stocks on the momentum watchlist right now";
    const hint = hidden && !rows.length ? "Turn off Weekly options to see them." : "Stocks appear when a strong mover goes quiet near its 21 EMA.";
    renderTable("momentumTable", "momentum", rows, [
      { label: "Stock Name", render: (r) => `${symHtml(r)}<div class="cell-sub">${esc(r.sector || "")}</div>`, sort: (r) => String(r.symbol) },
      { label: "Tightness", render: (r) => statusHtml(r) + missing(r), sort: (r) => (r.status === "TIGHT" ? 0 : 1) },
      { label: "Big Move", render: moveHtml, sort: num("move_pct") },
      { label: "Last", render: (r) => fmtNum(r.last_close), sort: num("last_close") },
      { label: "vs 21 EMA", render: pct("dist_ema21_pct"), sort: num("dist_ema21_pct") },
      { label: "Range vs Before", render: rangeHtml, sort: num("range_x") },
      { label: "Off High", render: pct("off_high_pct"), sort: num("off_high_pct") },
      { label: "1M", render: pct("perf_1m"), sort: num("perf_1m") },
      { label: "3M", render: pct("perf_3m"), sort: num("perf_3m") },
      { label: "1Y", render: pct("perf_1y"), sort: num("perf_1y") },
      { label: "RS Rank", render: (r) => (r.rs_rank == null ? dash : esc(fmtNum(r.rs_rank, 0))), sort: num("rs_rank") },
      { label: "ATR%", render: (r) => `${esc(fmtNum(r.atr_pct, 1))}%`, sort: num("atr_pct") },
    ], title, hint);

    const host = document.getElementById("momentumCards");
    host.innerHTML = rows.length
      ? (state.renderedRows.momentum || rows).map((r) => `
        <div class="m-card" data-symbol="${esc(r.symbol)}" data-tf="1d">
          <div class="m-card-top"><div>${symHtml(r)}</div><div>${statusHtml(r)}</div></div>
          <div class="m-card-grid">
            <div class="m-kv"><span>Big move</span>+${esc(fmtNum(r.move_pct, 0))}% ${esc(MOVES[r.move] || "")}</div>
            <div class="m-kv"><span>Last / vs 21 EMA</span>${fmtNum(r.last_close)} / ${pct("dist_ema21_pct")(r)}</div>
            <div class="m-kv"><span>Range vs before</span>${rangeHtml(r)}</div>
            <div class="m-kv"><span>Off high</span>${pct("off_high_pct")(r)}</div>
            <div class="m-kv"><span>1M / 3M</span>${pct("perf_1m")(r)} / ${pct("perf_3m")(r)}</div>
            <div class="m-kv"><span>RS / ATR</span>${r.rs_rank == null ? dash : esc(fmtNum(r.rs_rank, 0))} / ${esc(fmtNum(r.atr_pct, 1))}%</div>
          </div>
        </div>`).join("")
      : `<div class="empty-state-box"><strong>${esc(title)}</strong><div>${esc(hint)}</div></div>`;
    wireStarButtons(host);
    host.querySelectorAll(".m-card[data-symbol]").forEach((el) => el.addEventListener("click", () => {
      state.activeTableKey = "momentum";
      selectSymbol(el.getAttribute("data-symbol"), "1d", true);
    }));
  }

  // ---- Earnings ----
  const EARNINGS_TIME_WORDS = { BMO: "before the open", AMC: "after the close" };

  function earningsBadgeHtml(info) {
    if (!info || info.days == null || info.days < 0 || info.days > 7) return "";
    const when = info.days === 0 ? (info.est ? "~today" : "today") : `${info.est ? "~" : ""}${info.days}d`;
    const timeShort = info.time ? ` ${info.time}` : "";
    const title = `Earnings ${info.est ? "expected around " : ""}${info.date || ""}${info.est ? " (the company has not confirmed the date)" : ""}${info.time ? `, ${EARNINGS_TIME_WORDS[info.time] || info.time}` : ""}. Results can gap the stock past the stop or target.`;
    return `<span class="earn-badge" title="${esc(title)}">${esc(`Earnings ${when}${timeShort}`)}</span>`;
  }

  /** Upcoming earnings (within 7 days) for a symbol from anything in summary.json that carries it. */
  function earningsFor(sym) {
    const S = String(sym || "").toUpperCase();
    const sm = state.summary || {};
    for (const t of ((sm.trades && sm.trades.items) || [])) {
      if (t.symbol === S && t.earnings_next) return t.earnings_next;
    }
    for (const tf of Object.keys(sm.results || {})) {
      const g = sm.results[tf] || {};
      for (const k of ["breakouts", "watchlist", "near_misses"]) {
        const r = (g[k] || []).find((x) => x.symbol === S && x.earnings_days != null);
        if (r) return { date: r.earnings_date, days: r.earnings_days, time: r.earnings_time, est: r.earnings_est };
      }
    }
    return null;
  }

  // ---- Market Check ----
  const MARKET_STATES = {
    HEALTHY: { label: "Healthy", icon: "&#9650;", cls: "mc-healthy", note: "SPY is above its 50- and 200-day averages and most stocks are above their 21-day EMA. Breakouts have the wind behind them." },
    CAUTION: { label: "Caution", icon: "&#9670;", cls: "mc-caution", note: "Mixed signals: the trend or breadth is slipping. Be pickier and consider smaller size." },
    WEAK: { label: "Weak", icon: "&#9660;", cls: "mc-weak", note: "SPY is below its 200-day average, or below its 50-day with weak breadth. Breakouts fail more often here." },
  };

  function renderMarketCheck() {
    const el = document.getElementById("marketCheck");
    if (!el) return;
    const mc = state.summary && state.summary.market_check;
    if (!mc || !mc.state) {
      el.classList.add("hidden");
      return;
    }
    const st = MARKET_STATES[mc.state] || MARKET_STATES.CAUTION;
    const pct = (v) => (v == null ? "-" : `${v > 0 ? "+" : ""}${fmtNum(v)}%`);
    const pctCls = (v) => (v == null ? "" : v >= 0 ? "pos" : "neg");
    const idx = (mc.indexes || [])
      .map((i) => `
        <div class="mc-item" title="${esc(i.label)} close ${esc(fmtNum(i.close))} on ${esc(i.as_of || "")}. 50-day avg ${esc(fmtNum(i.sma50))}${i.sma200 != null ? `, 200-day avg ${esc(fmtNum(i.sma200))}` : ""}.">
          <span class="mc-k">${esc(i.symbol)}</span>
          <span class="mc-v">${esc(fmtNum(i.close))} <span class="${pctCls(i.change_pct)}">${esc(pct(i.change_pct))}</span></span>
          <span class="mc-s">vs 50d <span class="${pctCls(i.vs_sma50_pct)}">${esc(pct(i.vs_sma50_pct))}</span> &middot; vs 200d <span class="${pctCls(i.vs_sma200_pct)}">${esc(pct(i.vs_sma200_pct))}</span></span>
        </div>`)
      .join("");
    const b = mc.breadth;
    const breadth = b
      ? `<div class="mc-item" title="${esc(`${b.above_ema21} of ${b.total} scanned stocks closed above their 21-day EMA.`)}">
          <span class="mc-k">Breadth</span>
          <span class="mc-v">${esc(fmtNum(b.pct, 0))}%</span>
          <span class="mc-s">of stocks above their 21-day EMA</span>
        </div>`
      : "";
    const bk = mc.breakouts || {};
    const tfs = ["1w", "1d", "1h"].filter((t) => bk[t] != null);
    const firing = tfs.length
      ? `<div class="mc-item" title="Breakouts passing every rule in the latest scan.">
          <span class="mc-k">Breakouts now</span>
          <span class="mc-v">${tfs.map((t) => `${esc(t.toUpperCase())} ${esc(bk[t])}`).join(" &middot; ")}</span>
          <span class="mc-s">${esc(fmtNum(((mc.evaluated || {})["1d"]) || 0, 0))} stocks scanned</span>
        </div>`
      : "";
    el.innerHTML = `
      <div class="mc-state ${st.cls}">
        <span class="mc-eyebrow">Market check</span>
        <strong><span aria-hidden="true">${st.icon}</span> ${esc(st.label)}</strong>
        <span class="mc-note">${esc(st.note)}</span>
      </div>
      <div class="mc-items">${idx}${breadth}${firing}</div>`;
    el.classList.remove("hidden");
  }


  // ---- My Positions (browser-only) ----
  const POSITIONS_KEY = "tightcoil_positions_v1";
  const SEEN_POSITION_KEY = "tightcoil_seen_position_events_v1";

  function loadPositions() {
    try {
      const raw = JSON.parse(localStorage.getItem(POSITIONS_KEY) || "[]");
      state.positions = Array.isArray(raw) ? raw.filter((p) => p && p.symbol && Number(p.buy_price) > 0) : [];
    } catch (e) {
      state.positions = [];
    }
  }

  function savePositions() {
    try { localStorage.setItem(POSITIONS_KEY, JSON.stringify(state.positions)); } catch (e) {}
  }

  function todayIso() {
    return new Date().toLocaleDateString("en-CA");
  }

  function numOrNull(v) {
    if (v === "" || v == null) return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function openPositionFor(sym) {
    const S = String(sym || "").toUpperCase();
    return state.positions.find((p) => p.symbol === S && !p.sold_on);
  }

  function buyButtonHtml(trade, src) {
    if (!trade || !["PENDING", "OPEN"].includes(trade.status)) return "";
    const held = openPositionFor(trade.symbol);
    const srcAttr = src ? ` data-buy-src="${esc(src)}"` : "";
    return held
      ? `<button type="button" class="buy-btn held" data-goto-positions="1" title="You hold ${esc(trade.symbol)}: open My Positions">Holding</button>`
      : `<button type="button" class="buy-btn" data-buy-trade="${esc(trade.id)}"${srcAttr} title="Record that you bought ${esc(trade.symbol)}">I bought</button>`;
  }

  function lastPriceFor(sym) {
    const S = String(sym || "").toUpperCase();
    const sm = state.summary || {};
    const lp = (sm.last_prices || {})[S];
    if (lp && lp[0] != null) return { price: Number(lp[0]), time: lp[1] };
    const t = ((sm.trades && sm.trades.items) || []).find((x) => x.symbol === S && x.last_price != null);
    if (t) return { price: Number(t.last_price), time: t.last_time };
    return null;
  }

  function positionMetrics(p) {
    const buy = Number(p.buy_price);
    const stop = numOrNull(p.stop);
    const target = numOrNull(p.target);
    const shares = numOrNull(p.shares);
    const sold = p.sold_on && numOrNull(p.sell_price) != null;
    const lp = sold ? { price: Number(p.sell_price), time: p.sold_on } : lastPriceFor(p.symbol);
    const px = lp ? lp.price : null;
    const risk = stop != null && stop < buy ? buy - stop : null;
    const m = {
      price: px,
      priceTime: lp ? lp.time : null,
      pnlPct: px != null ? (px / buy - 1) * 100 : null,
      pnlUsd: px != null && shares != null ? (px - buy) * shares : null,
      r: px != null && risk ? (px - buy) / risk : null,
      status: "HOLDING",
    };
    if (sold) m.status = "SOLD";
    else if (px == null) m.status = "NO_PRICE";
    else if (stop != null && px <= stop) m.status = "AT_STOP";
    else if (target != null && px >= target) m.status = "AT_TARGET";
    else if (p.breakout_level != null && px < Number(p.breakout_level)) m.status = "BELOW_BREAKOUT";
    return m;
  }

  const POSITION_STATUS = {
    HOLDING: ["tag-tracking", "Holding"],
    AT_STOP: ["tag-hit-sl", "At or below stop"],
    AT_TARGET: ["tag-hit-target", "Target reached"],
    BELOW_BREAKOUT: ["tag-warn", "Below breakout"],
    NO_PRICE: ["tag-closed", "No price yet"],
    SOLD: ["tag-closed", "Sold"],
  };

  function fmtUsd(v) {
    if (v == null) return '<span class="muted-dash">&ndash;</span>';
    const cls = v > 0 ? "pos" : v < 0 ? "neg" : "";
    return `<span class="${cls}">${v < 0 ? "&minus;" : v > 0 ? "+" : ""}$${esc(Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }))}</span>`;
  }

  function fmtPctCell(v) {
    if (v == null) return '<span class="muted-dash">&ndash;</span>';
    return `<span class="${v > 0 ? "pos" : v < 0 ? "neg" : ""}">${v > 0 ? "+" : ""}${esc(fmtNum(v))}%</span>`;
  }

  function renderPositions() {
    const tabCount = document.getElementById("positionsTabCount");
    const open = state.positions.filter((p) => !p.sold_on);
    const sold = state.positions.filter((p) => p.sold_on);
    if (tabCount) tabCount.textContent = open.length ? String(open.length) : "";
    const bento = document.getElementById("positionsBento");
    const openTable = document.getElementById("openPositionsTable");
    const soldTable = document.getElementById("closedPositionsTable");
    if (!bento || !openTable || !soldTable) return;

    const om = open.map((p) => [p, positionMetrics(p)]);
    const sm = sold.map((p) => [p, positionMetrics(p)]);
    const sum = (arr, f) => arr.reduce((a, x) => a + (f(x) ?? 0), 0);
    const openUsdKnown = om.filter(([, m]) => m.pnlUsd != null);
    const openR = om.filter(([, m]) => m.r != null);
    const soldR = sm.filter(([, m]) => m.r != null);
    const wins = sm.filter(([, m]) => (m.pnlPct ?? 0) > 0).length;
    const warn = om.filter(([, m]) => ["AT_STOP", "BELOW_BREAKOUT"].includes(m.status)).length;
    const signedR = (v) => `${v > 0 ? "+" : ""}${fmtNum(v)}R`;
    const priced = om.filter(([, m]) => m.pnlPct != null);
    const avgPct = priced.length ? sum(priced, ([, m]) => m.pnlPct) / priced.length : null;
    const cards = [
      { label: "Open Positions", val: String(open.length), tag: "MINE", bg: "bg-coral", cls: "", sub: warn ? `${warn} at stop or below breakout` : "None at stop or below breakout" },
      { label: "Open P/L", val: openUsdKnown.length ? null : avgPct != null ? `${avgPct > 0 ? "+" : ""}${fmtNum(avgPct)}%` : "-", html: openUsdKnown.length ? fmtUsd(sum(openUsdKnown, ([, m]) => m.pnlUsd)) : null, tag: "OPEN", bg: "bg-yellow", cls: "", sub: openUsdKnown.length ? `${openUsdKnown.length} of ${open.length} with share counts` : "Average % (add shares for $)" },
      { label: "Open R", val: openR.length ? signedR(sum(openR, ([, m]) => m.r)) : "-", tag: "R", bg: "bg-cyan", cls: sum(openR, ([, m]) => m.r) >= 0 ? "pos" : "neg", sub: "Summed over positions with a stop" },
      { label: "Sold", val: soldR.length ? signedR(sum(soldR, ([, m]) => m.r)) : sold.length ? String(sold.length) : "-", tag: "DONE", bg: "bg-mint", cls: sum(soldR, ([, m]) => m.r) >= 0 ? "pos" : "neg", sub: sold.length ? `${sold.length} sold · ${wins} at a profit${sm.some(([, m]) => m.pnlUsd != null) ? ` · ${sum(sm, ([, m]) => m.pnlUsd) >= 0 ? "+" : "-"}$${Math.abs(sum(sm, ([, m]) => m.pnlUsd)).toFixed(2)}` : ""}` : "Nothing sold yet" },
    ];
    bento.innerHTML = cards
      .map((c) => `
      <div class="bento-cell outcome-tile">
        <div class="bento-cell-top"><span class="bento-label">${esc(c.label)}</span><span class="bento-tag ${c.bg}">${esc(c.tag)}</span></div>
        <div class="bento-val ${c.cls}">${c.html != null ? c.html : esc(c.val)}</div>
        <div class="bento-sub">${esc(c.sub || "")}</div>
      </div>`)
      .join("");

    const dash = '<span class="muted-dash">&ndash;</span>';
    const num = (v) => (v == null || v === "" ? dash : esc(fmtNum(v)));
    const actions = (p, sell) => `<span class="pos-actions">${sell ? `<button type="button" class="btn-sm" data-pos-action="sell" data-pos-id="${esc(p.id)}">Sell</button>` : ""}<button type="button" class="btn-sm" data-pos-action="edit" data-pos-id="${esc(p.id)}">Edit</button><button type="button" class="btn-sm btn-ghost" data-pos-action="remove" data-pos-id="${esc(p.id)}" aria-label="Remove ${esc(p.symbol)}">Remove</button></span>`;
    const symCell = (p) => `<span class="sym-cell"><strong>${esc(p.symbol)}</strong>${p.tf ? ` <span class="muted">${esc(String(p.tf).toUpperCase())}</span>` : ""}${p.sold_on ? "" : earningsBadgeHtml(earningsFor(p.symbol))}</span>${p.note ? `<div class="cell-sub">${esc(p.note)}</div>` : ""}`;

    if (!open.length) {
      openTable.innerHTML = `<tbody><tr><td class="empty-row"><div class="empty-state-box"><strong>No open positions</strong><div>Press <b>I bought</b> on an open trade in Track Record, <b>I bought this</b> on a chart, or <b>Add position</b> above.</div></div></td></tr></tbody>`;
    } else {
      const rows = om
        .sort((a, b) => String(b[0].bought_on).localeCompare(String(a[0].bought_on)))
        .map(([p, m]) => {
          const [cls, label] = POSITION_STATUS[m.status];
          return `<tr data-symbol="${esc(p.symbol)}">
            <td>${symCell(p)}</td>
            <td>${esc(p.bought_on || "")}</td>
            <td>${num(p.buy_price)}</td>
            <td>${p.shares != null ? esc(p.shares) : dash}</td>
            <td>${num(p.stop)}</td>
            <td>${num(p.target)}</td>
            <td>${num(m.price)}${m.priceTime ? `<div class="cell-sub">${esc(fmtSignalTime(m.priceTime))}</div>` : ""}</td>
            <td>${fmtPctCell(m.pnlPct)}</td>
            <td>${fmtUsd(m.pnlUsd)}</td>
            <td>${fmtR(m.r != null ? Math.round(m.r * 100) / 100 : null)}</td>
            <td><span class="tag ${cls}">${esc(label)}</span></td>
            <td>${actions(p, true)}</td>
          </tr>`;
        })
        .join("");
      openTable.innerHTML = `<thead><tr><th>Stock</th><th>Bought</th><th>Price</th><th>Shares</th><th>Stop</th><th>Target</th><th>Last</th><th>P/L %</th><th>P/L $</th><th>R</th><th>Status</th><th></th></tr></thead><tbody>${rows}</tbody>`;
    }
    const openCards = document.getElementById("openPositionsCards");
    if (openCards) {
      openCards.innerHTML = !open.length
        ? `<div class="empty-state-box"><strong>No open positions</strong><div>Press <b>I bought</b> on an open trade in Track Record, <b>I bought this</b> on a chart, or <b>Add position</b> above.</div></div>`
        : om.map(([p, m]) => {
          const [cls, label] = POSITION_STATUS[m.status];
          return `<div class="m-card" data-symbol="${esc(p.symbol)}">
            <div class="m-card-top"><div>${symCell(p)}</div><span class="tag ${cls}">${esc(label)}</span></div>
            <div class="m-card-grid">
              <div class="m-kv"><span>Bought</span>${num(p.buy_price)} <span class="cell-sub">${esc(p.bought_on || "")}</span></div>
              <div class="m-kv"><span>Last</span>${num(m.price)}</div>
              <div class="m-kv"><span>P/L</span>${fmtPctCell(m.pnlPct)}${m.pnlUsd != null ? ` ${fmtUsd(m.pnlUsd)}` : ""}</div>
              <div class="m-kv"><span>Stop</span>${num(p.stop)}</div>
              <div class="m-kv"><span>Target</span>${num(p.target)}</div>
              <div class="m-kv"><span>R</span>${fmtR(m.r != null ? Math.round(m.r * 100) / 100 : null)}</div>
            </div>
            <div class="m-card-foot"><div>${p.shares != null ? `${esc(p.shares)} shares` : ""}</div>${actions(p, true)}</div>
          </div>`;
        }).join("");
    }

    if (!sold.length) {
      soldTable.innerHTML = `<tbody><tr><td class="empty-row"><div class="empty-state-box">Positions you mark as sold show up here with their result.</div></td></tr></tbody>`;
    } else {
      const rows = sm
        .sort((a, b) => String(b[0].sold_on).localeCompare(String(a[0].sold_on)))
        .map(([p, m]) => `<tr data-symbol="${esc(p.symbol)}">
            <td>${symCell(p)}</td>
            <td>${esc(p.bought_on || "")}</td>
            <td>${esc(p.sold_on || "")}</td>
            <td>${num(p.buy_price)}</td>
            <td>${num(p.sell_price)}</td>
            <td>${p.shares != null ? esc(p.shares) : dash}</td>
            <td>${fmtPctCell(m.pnlPct)}</td>
            <td>${fmtUsd(m.pnlUsd)}</td>
            <td>${fmtR(m.r != null ? Math.round(m.r * 100) / 100 : null)}</td>
            <td>${actions(p, false)}</td>
          </tr>`)
        .join("");
      soldTable.innerHTML = `<thead><tr><th>Stock</th><th>Bought</th><th>Sold</th><th>Buy</th><th>Sell</th><th>Shares</th><th>P/L %</th><th>P/L $</th><th>R</th><th></th></tr></thead><tbody>${rows}</tbody>`;
    }
    const soldCards = document.getElementById("closedPositionsCards");
    if (soldCards) {
      soldCards.innerHTML = !sold.length
        ? `<div class="empty-state-box">Positions you mark as sold show up here with their result.</div>`
        : sm.map(([p, m]) => `<div class="m-card" data-symbol="${esc(p.symbol)}">
            <div class="m-card-top"><div>${symCell(p)}</div>${fmtR(m.r != null ? Math.round(m.r * 100) / 100 : null)}</div>
            <div class="m-card-grid">
              <div class="m-kv"><span>Bought</span>${num(p.buy_price)} <span class="cell-sub">${esc(p.bought_on || "")}</span></div>
              <div class="m-kv"><span>Sold</span>${num(p.sell_price)} <span class="cell-sub">${esc(p.sold_on || "")}</span></div>
              <div class="m-kv"><span>P/L</span>${fmtPctCell(m.pnlPct)}${m.pnlUsd != null ? ` ${fmtUsd(m.pnlUsd)}` : ""}</div>
            </div>
            <div class="m-card-foot"><div></div>${actions(p, false)}</div>
          </div>`).join("");
    }
  }

  // Dialog: mode "buy" (new), "edit" (existing), "sell" (mark sold)
  let positionDialogCtx = null;

  function openPositionDialog(mode, data) {
    const dlg = document.getElementById("positionDialog");
    const form = document.getElementById("positionForm");
    if (!dlg || !form) return;
    positionDialogCtx = { mode, data };
    const f = form.elements;
    const d = data || {};
    const set = (name, v) => { if (f[name]) f[name].value = v == null ? "" : String(v); };
    ["symbol", "bought_on", "buy_price", "shares", "stop", "target", "note", "sold_on", "sell_price"].forEach((k) => set(k, d[k]));
    if (!d.bought_on) set("bought_on", todayIso());
    const selling = mode === "sell";
    document.getElementById("positionBuyFields").classList.toggle("hidden", selling);
    document.getElementById("positionSellFields").classList.toggle("hidden", !selling && !(mode === "edit" && d.sold_on));
    if (selling) {
      set("sold_on", d.sold_on || todayIso());
      const lp = lastPriceFor(d.symbol);
      set("sell_price", d.sell_price != null ? d.sell_price : lp ? lp.price : "");
    }
    f.symbol.readOnly = mode !== "buy" || !!d.trade_id;
    document.getElementById("positionDialogTitle").textContent = selling ? `Sell ${d.symbol}` : mode === "edit" ? `Edit ${d.symbol}` : d.symbol ? `I bought ${d.symbol}` : "Add position";
    document.getElementById("positionDialogSub").textContent = selling
      ? "Enter the price you sold at. The result moves to Sold."
      : d.trade_id && mode === "buy"
        ? "Filled in from the trade plan. Change anything to match what you actually did."
        : "Saved in this browser only.";
    document.getElementById("positionFormError").textContent = "";
    if (typeof dlg.showModal === "function") dlg.showModal();
    else dlg.setAttribute("open", "");
    (selling ? f.sell_price : mode === "buy" && d.symbol ? f.buy_price : f.symbol).focus();
  }

  function closePositionDialog() {
    const dlg = document.getElementById("positionDialog");
    if (dlg && dlg.open) dlg.close();
    positionDialogCtx = null;
  }

  function submitPositionDialog() {
    const ctx = positionDialogCtx;
    const form = document.getElementById("positionForm");
    const errEl = document.getElementById("positionFormError");
    if (!ctx || !form) return;
    const f = form.elements;
    const err = (msg) => { errEl.textContent = msg; return false; };
    if (ctx.mode === "sell") {
      const sp = numOrNull(f.sell_price.value);
      if (!(sp > 0)) return err("Enter the price you sold at.");
      if (!f.sold_on.value) return err("Enter the date you sold.");
      const p = state.positions.find((x) => x.id === ctx.data.id);
      if (p) Object.assign(p, { sell_price: sp, sold_on: f.sold_on.value });
    } else {
      const sym = String(f.symbol.value || "").trim().toUpperCase().replace(/[^A-Z0-9.\-]/g, "");
      const buy = numOrNull(f.buy_price.value);
      const stop = numOrNull(f.stop.value);
      const target = numOrNull(f.target.value);
      const shares = numOrNull(f.shares.value);
      if (!sym) return err("Enter the stock symbol.");
      if (!(buy > 0)) return err("Enter the price you paid.");
      if (!f.bought_on.value) return err("Enter the date you bought.");
      if (stop != null && stop >= buy) return err("The stop should be below the price you paid.");
      if (target != null && target <= buy) return err("The target should be above the price you paid.");
      if (shares != null && shares < 0) return err("Shares can't be negative.");
      const fields = { symbol: sym, buy_price: buy, bought_on: f.bought_on.value, shares, stop, target, note: String(f.note.value || "").trim() };
      if (ctx.mode === "edit") {
        const p = state.positions.find((x) => x.id === ctx.data.id);
        if (p) {
          Object.assign(p, fields);
          if (p.sold_on) {
            const sp = numOrNull(f.sell_price.value);
            if (sp > 0) p.sell_price = sp;
            if (f.sold_on.value) p.sold_on = f.sold_on.value;
          }
        }
      } else {
        state.positions.push(Object.assign({
          id: `${sym}-${Date.now().toString(36)}`,
          trade_id: ctx.data && ctx.data.trade_id ? ctx.data.trade_id : null,
          tf: ctx.data && ctx.data.tf ? ctx.data.tf : null,
          breakout_level: ctx.data && ctx.data.breakout_level != null ? ctx.data.breakout_level : null,
          created_at: new Date().toISOString(),
          sold_on: null,
          sell_price: null,
        }, fields));
      }
    }
    savePositions();
    closePositionDialog();
    renderPositions();
    renderOutcomesView();
    return true;
  }

  function prefillFromTrade(t) {
    const buy = t.entry_price != null ? t.entry_price : t.last_price != null ? t.last_price : t.signal_close;
    return {
      symbol: t.symbol,
      trade_id: t.id,
      tf: t.trigger_tf,
      buy_price: buy,
      stop: t.stop,
      target: t.target != null ? t.target : isTrendTrade(t) ? null : (buy != null && t.stop != null && buy > t.stop ? Math.round((buy + 2 * (buy - t.stop)) * 100) / 100 : null),
      breakout_level: t.breakout_level,
    };
  }

  function prefillForSymbol(sym) {
    const S = String(sym || "").toUpperCase();
    const sm = state.summary || {};
    const t = ((sm.trades && sm.trades.items) || []).find((x) => x.symbol === S && ["PENDING", "OPEN"].includes(x.status));
    if (t) return prefillFromTrade(t);
    const tfs = [state.chartTf, "1h", "1d", "1w"].filter((v, i, a) => v && a.indexOf(v) === i);
    for (const tf of tfs) {
      const g = (sm.results || {})[tf] || {};
      for (const k of ["breakouts", "watchlist", "near_misses"]) {
        const r = (g[k] || []).find((x) => x.symbol === S);
        if (r) return { symbol: S, tf, buy_price: r.close, stop: r.stop, target: r.target_2r, breakout_level: r.breakout_level };
      }
    }
    const lp = lastPriceFor(S);
    return { symbol: S, buy_price: lp ? lp.price : null };
  }

  function exportPositions() {
    const blob = new Blob([JSON.stringify({ app: "tight-coil-us", version: 1, exported_at: new Date().toISOString(), positions: state.positions }, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `tightcoil-positions-${todayIso()}.json`;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 500);
  }

  function importPositions(file) {
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const data = JSON.parse(String(reader.result || ""));
        const list = Array.isArray(data) ? data : data && Array.isArray(data.positions) ? data.positions : null;
        if (!list) throw new Error("no positions in file");
        const clean = list.filter((p) => p && typeof p.symbol === "string" && Number(p.buy_price) > 0).map((p) => ({
          id: String(p.id || `${p.symbol}-${Math.random().toString(36).slice(2, 8)}`),
          symbol: String(p.symbol).toUpperCase().replace(/[^A-Z0-9.\-]/g, ""),
          trade_id: p.trade_id ? String(p.trade_id) : null,
          tf: p.tf ? String(p.tf) : null,
          bought_on: String(p.bought_on || "").slice(0, 10),
          buy_price: Number(p.buy_price),
          shares: numOrNull(p.shares),
          stop: numOrNull(p.stop),
          target: numOrNull(p.target),
          breakout_level: numOrNull(p.breakout_level),
          note: String(p.note || "").slice(0, 140),
          created_at: p.created_at || null,
          sold_on: p.sold_on ? String(p.sold_on).slice(0, 10) : null,
          sell_price: numOrNull(p.sell_price),
        }));
        const byId = new Map(state.positions.map((p) => [p.id, p]));
        clean.forEach((p) => byId.set(p.id, p));
        state.positions = Array.from(byId.values());
        savePositions();
        renderPositions();
        renderOutcomesView();
        window.alert(`Imported ${clean.length} position${clean.length === 1 ? "" : "s"}.`);
      } catch (e) {
        window.alert(`Couldn't import that file (${e.message}).`);
      }
    };
    reader.readAsText(file);
  }

  function checkPositionNotifications(fireAlerts) {
    const events = new Map();
    for (const p of state.positions) {
      if (p.sold_on) continue;
      const m = positionMetrics(p);
      if (["AT_STOP", "AT_TARGET", "BELOW_BREAKOUT"].includes(m.status)) events.set(`${p.id}|${m.status}`, [p, m]);
    }
    let prev = null;
    try { prev = JSON.parse(localStorage.getItem(SEEN_POSITION_KEY) || "null"); } catch (e) {}
    try { localStorage.setItem(SEEN_POSITION_KEY, JSON.stringify(Array.from(events.keys()))); } catch (e) {}
    if (!Array.isArray(prev)) return;
    const prevSet = new Set(prev);
    const fresh = Array.from(events.entries()).filter(([k]) => !prevSet.has(k)).map(([, v]) => v);
    if (!fireAlerts || !state.notifyEnabled || !fresh.length || typeof Notification === "undefined" || Notification.permission !== "granted") return;
    const body = fresh.slice(0, 4).map(([p, m]) => `${p.symbol} ${POSITION_STATUS[m.status][1].toLowerCase()} (${fmtNum(m.price)})`).join(", ");
    new Notification(`Tight-Coil: your position${fresh.length === 1 ? "" : "s"}`, { body });
  }

  function wirePositions() {
    // Capture phase so row click handlers (open chart) don't also fire.
    document.addEventListener("click", (e) => {
      const buy = e.target.closest("[data-buy-trade]");
      const go = e.target.closest("[data-goto-positions]");
      const act = e.target.closest("[data-pos-action]");
      if (!buy && !go && !act) return;
      e.stopPropagation();
      e.preventDefault();
      if (buy) {
        const bsrc = buy.getAttribute("data-buy-src");
        const pbs = (state.summary || {}).pullbacks || {};
        const pool = bsrc === "pullbacks" ? ((pbs.trades || {}).items || [])
          : bsrc === "base_pullbacks" ? ((pbs.base_trades || {}).items || [])
          : bsrc === "cup_pullbacks" ? ((pbs.cup_trades || {}).items || [])
          : bsrc === "base2_pullbacks" ? ((pbs.base2_trades || {}).items || [])
          : (((state.summary || {}).trades || {}).items || []);
        const t = pool.find((x) => x.id === buy.getAttribute("data-buy-trade"));
        if (t) openPositionDialog("buy", prefillFromTrade(t));
      } else if (go) {
        setNavActive("positions");
        switchView("positions");
      } else {
        const p = state.positions.find((x) => x.id === act.getAttribute("data-pos-id"));
        if (!p) return;
        const a = act.getAttribute("data-pos-action");
        if (a === "sell") openPositionDialog("sell", p);
        else if (a === "edit") openPositionDialog("edit", p);
        else if (a === "remove" && window.confirm(`Remove ${p.symbol} from My Positions? This can't be undone (export first if unsure).`)) {
          state.positions = state.positions.filter((x) => x.id !== p.id);
          savePositions();
          renderPositions();
          renderOutcomesView();
        }
      }
    }, true);

    document.getElementById("positionForm")?.addEventListener("submit", (e) => {
      e.preventDefault();
      submitPositionDialog();
    });
    document.getElementById("positionDialogCancel")?.addEventListener("click", closePositionDialog);
    document.getElementById("positionDialogClose")?.addEventListener("click", closePositionDialog);
    document.getElementById("positionDialog")?.addEventListener("close", () => { positionDialogCtx = null; });
    document.getElementById("addPositionBtn")?.addEventListener("click", () => openPositionDialog("buy", {}));
    document.getElementById("buyFromChartBtn")?.addEventListener("click", () => {
      if (!state.selectedSymbol) return;
      const held = openPositionFor(state.selectedSymbol);
      if (held) openPositionDialog("edit", held);
      else openPositionDialog("buy", prefillForSymbol(state.selectedSymbol));
    });
    document.getElementById("exportPositionsBtn")?.addEventListener("click", exportPositions);
    const fileIn = document.getElementById("importPositionsFile");
    document.getElementById("importPositionsBtn")?.addEventListener("click", () => fileIn && fileIn.click());
    fileIn?.addEventListener("change", () => {
      if (fileIn.files && fileIn.files[0]) importPositions(fileIn.files[0]);
      fileIn.value = "";
    });
    window.addEventListener("storage", (e) => {
      if (e.key === POSITIONS_KEY) { loadPositions(); renderPositions(); }
    });
  }

  // ---- Navigation & Synced Filters ----
  function setUniverse(univVal) {
    state.univ = univVal;
    document.querySelectorAll("#univTabs .univ-item").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-univ") === univVal);
    });
    document.querySelectorAll("#mobileUnivTabs .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-muniv") === univVal);
    });
    renderTables();
  }

  function setSearchQuery(val) {
    state.search = val || "";
    const desk = document.getElementById("searchInput");
    const mob = document.getElementById("mobileSearchInput");
    if (desk && desk.value !== state.search) desk.value = state.search;
    if (mob && mob.value !== state.search) mob.value = state.search;
    renderTables();
  }

  function switchView(viewName, scrollTargetId) {
    const view = ["signals", "outcomes", "positions", "pullbacks", "momentum"].includes(viewName) ? viewName : "scanner";
    document.querySelectorAll("#viewTabs .view-tab[data-view]").forEach((b) => {
      const active = b.getAttribute("data-view") === view;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.getElementById("scannerView").classList.toggle("hidden", view !== "scanner");
    document.getElementById("signalsView").classList.toggle("hidden", view !== "signals");
    document.getElementById("outcomesView")?.classList.toggle("hidden", view !== "outcomes");
    document.getElementById("positionsView")?.classList.toggle("hidden", view !== "positions");
    document.getElementById("pullbacksView")?.classList.toggle("hidden", view !== "pullbacks");
    document.getElementById("momentumView")?.classList.toggle("hidden", view !== "momentum");
    if (view === "positions") renderPositions();
    if (view === "pullbacks") renderPullbacks();

    const crumbSection = document.getElementById("breadcrumbSection");
    if (crumbSection) {
      const labelMap = { scanner: "Scanner", signals: "Signals Log", outcomes: "Track Record", positions: "My Positions", pullbacks: "Pullbacks", momentum: "Momentum Watchlist", watchlist: "Watchlist", nearmisses: "Near Misses" };
      crumbSection.textContent = labelMap[scrollTargetId || view] || "Scanner";
    }

    if (scrollTargetId) {
      const map = { watchlist: "watchlistCard", nearmisses: "nearMissCard", signals: "signalsView", outcomes: "outcomesView", positions: "positionsView", pullbacks: "pullbacksView", momentum: "momentumView" };
      const target = document.getElementById(map[scrollTargetId]);
      // Views are wrappers; their first section carries the offset for the sticky top bar.
      const el = target && (target.querySelector(".sec-block") || target);
      if (el) {
        const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        // Another view replaces the content, so jump to it; only glide within the scanner page.
        el.scrollIntoView({ behavior: reduced || view !== "scanner" ? "auto" : "smooth", block: "start" });
      }
    }
  }

  function setNavActive(nav) {
    document.querySelectorAll("#sidebarNav .nav-item[data-nav], #mobileBottomNav .mnav-item[data-nav]").forEach((n) => {
      n.classList.toggle("active", n.getAttribute("data-nav") === nav);
    });
  }

  function goTo(nav) {
    setNavActive(nav);
    if (nav === "signals") switchView("signals", "signals");
    else if (nav === "outcomes") switchView("outcomes", "outcomes");
    else if (nav === "positions") switchView("positions", "positions");
    else if (nav === "pullbacks") switchView("pullbacks", "pullbacks");
    else if (nav === "momentum") switchView("momentum", "momentum");
    else switchView("scanner", nav === "scanner" ? null : nav);
  }

  function enhanceTabs() {
    const panels = { scanner: "scannerView", signals: "signalsView", outcomes: "outcomesView", positions: "positionsView", pullbacks: "pullbacksView", momentum: "momentumView" };
    document.querySelectorAll("#viewTabs .view-tab[data-view]").forEach((b) => {
      const v = b.getAttribute("data-view");
      const panel = document.getElementById(panels[v]);
      b.id = `tab-${v}`;
      b.setAttribute("aria-controls", panels[v]);
      if (panel) {
        panel.setAttribute("role", "tabpanel");
        panel.setAttribute("aria-labelledby", b.id);
      }
    });
  }

  function stepSymbolSelection(delta) {
    const order = [state.activeTableKey, "breakouts", "watchlist", "near_misses", "forward", "signals"];
    let activeList = [];
    for (const k of order) {
      const rows = state.renderedRows[k] || [];
      if (rows.length && (!activeList.length || rows.some((r) => r.symbol === state.selectedSymbol))) {
        activeList = rows;
        state.activeTableKey = k;
        if (rows.some((r) => r.symbol === state.selectedSymbol)) break;
      }
    }
    if (!activeList.length) return;
    const curIdx = activeList.findIndex((r) => r.symbol === state.selectedSymbol);
    const nextIdx = curIdx < 0 ? 0 : Math.max(0, Math.min(activeList.length - 1, curIdx + delta));
    const nextRow = activeList[nextIdx];
    const nextSym = nextRow && nextRow.symbol;
    if (nextSym && nextSym !== state.selectedSymbol) {
      const nextTf = nextRow.timeframe ? String(nextRow.timeframe).toLowerCase() : state.tf;
      selectSymbol(nextSym, nextTf, false);
      const rowEl = document.querySelector(`.data-table tbody tr[data-symbol="${CSS.escape(nextSym)}"]`);
      rowEl?.scrollIntoView({ block: "nearest" });
      announce(`Selected ${nextSym}`);
    }
  }

  function wireControls() {
    const toggleTheme = () => applyTheme(state.theme === "dark" ? "light" : "dark", true);
    document.getElementById("themeToggle")?.addEventListener("click", toggleTheme);
    document.getElementById("themeToggleMob")?.addEventListener("click", toggleTheme);

    document.getElementById("howItWorksBtn")?.addEventListener("click", (e) => openDrawer(e.currentTarget));
    document.getElementById("howItWorksSideBtn")?.addEventListener("click", (e) => openDrawer(e.currentTarget));
    document.getElementById("howItWorksMobBtn")?.addEventListener("click", (e) => openDrawer(e.currentTarget));
    document.getElementById("drawerCloseBtn")?.addEventListener("click", closeDrawer);
    document.getElementById("drawerBackdrop")?.addEventListener("click", closeDrawer);
    document.getElementById("termPopoverClose")?.addEventListener("click", closeTermPopover);
    document.getElementById("notifyToggle")?.addEventListener("click", toggleBrowserNotify);
    document.getElementById("closeMobileChartBtn")?.addEventListener("click", () => closeChartDrawer(false));
    document.getElementById("chartDrawerBackdrop")?.addEventListener("click", () => closeChartDrawer(false));
    document.getElementById("prevChartBtn")?.addEventListener("click", () => stepSymbolSelection(-1));
    document.getElementById("nextChartBtn")?.addEventListener("click", () => stepSymbolSelection(1));

    document.getElementById("mobSearchJump")?.addEventListener("click", () => {
      const mob = document.getElementById("mobileSearchInput");
      if (mob) {
        mob.scrollIntoView({ behavior: "smooth", block: "center" });
        mob.focus();
      }
    });

    document.getElementById("heroCoverageBtn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      const pop = document.getElementById("skippedPopover");
      const btn = e.currentTarget;
      if (!pop) return;
      const hidden = pop.classList.toggle("hidden");
      btn.setAttribute("aria-expanded", hidden ? "false" : "true");
    });

    document.addEventListener("click", (e) => {
      if (!e.target.closest("#termPopover") && !e.target.closest(".th-help")) closeTermPopover();
      if (!e.target.closest(".hero-coverage-wrap")) {
        document.getElementById("skippedPopover")?.classList.add("hidden");
        document.getElementById("heroCoverageBtn")?.setAttribute("aria-expanded", "false");
      }
    });

    document.querySelectorAll("#tfTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.tf = btn.getAttribute("data-tf");
        document.querySelectorAll("#tfTabs .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        state.selectedSymbol = null;
        renderTables();
      });
    });

    document.querySelectorAll("#breakdownTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.breakdownDim = btn.getAttribute("data-bdim") || "timeframe";
        document.querySelectorAll("#breakdownTabs .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        renderOutcomesView();
      });
    });

    document.querySelectorAll("#curveTfTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.curveTf = btn.getAttribute("data-ctf") || "ALL";
        document.querySelectorAll("#curveTfTabs .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        renderRunningTotal(state.summary && state.summary.trades);
      });
    });

    // Redraw the running-total chart when its box changes width (window resize, or the tab becoming visible).
    const curveBox = document.getElementById("curveChart");
    if (curveBox && typeof ResizeObserver !== "undefined") {
      let curveW = 0, curveTimer = null;
      new ResizeObserver((entries) => {
        const w = Math.round(entries[0].contentRect.width);
        if (!w || w === curveW) return;
        curveW = w;
        clearTimeout(curveTimer);
        curveTimer = setTimeout(() => renderRunningTotal(state.summary && state.summary.trades), 100);
      }).observe(curveBox);
    }

    document.querySelectorAll("#tradeStatusTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.tradeStatus = btn.getAttribute("data-tstatus") || "ALL";
        document.querySelectorAll("#tradeStatusTabs .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        renderOutcomesView();
      });
    });

    document.querySelectorAll("#forwardTfTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.forwardTf = btn.getAttribute("data-ftf") || "ALL";
        document.querySelectorAll("#forwardTfTabs .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        renderOutcomesView();
      });
    });

    document.querySelectorAll("#univTabs .univ-item").forEach((btn) => {
      btn.addEventListener("click", () => setUniverse(btn.getAttribute("data-univ")));
    });
    document.querySelectorAll("#mobileUnivTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => setUniverse(btn.getAttribute("data-muniv")));
    });

    document.getElementById("tightOnlyToggle").addEventListener("change", (e) => {
      state.tightOnly = e.target.checked;
      renderTables();
    });
    document.getElementById("dryVolOnlyToggle").addEventListener("change", (e) => {
      state.dryVolOnly = e.target.checked;
      renderTables();
    });
    ["weeklyOptsToggle", "momentumOptsToggle"].forEach((id) => document.getElementById(id)?.addEventListener("change", (e) => {
      state.weeklyOptsOnly = e.target.checked;
      document.getElementById("weeklyOptsToggle").checked = e.target.checked;
      renderTables();
    }));
    document.getElementById("starredOnlyToggle")?.addEventListener("change", (e) => {
      state.starredOnly = e.target.checked;
      renderTables();
    });
    document.getElementById("bestSetupsBtn")?.addEventListener("click", (e) => {
      state.bestSetups = !state.bestSetups;
      const btn = e.currentTarget;
      btn.classList.toggle("active", state.bestSetups);
      btn.setAttribute("aria-pressed", state.bestSetups ? "true" : "false");
      if (state.bestSetups) {
        delete state.sort.breakoutTable;
        delete state.sort.watchlistTable;
      }
      renderTables();
    });

    document.getElementById("searchInput").addEventListener("input", (e) => setSearchQuery(e.target.value));
    document.getElementById("mobileSearchInput")?.addEventListener("input", (e) => setSearchQuery(e.target.value));

    document.querySelectorAll("#viewTabs .view-tab[data-view]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const v = btn.getAttribute("data-view");
        setNavActive(v);
        switchView(v);
      });
    });

    document.querySelectorAll("#sidebarNav .nav-item[data-nav], #mobileBottomNav .mnav-item[data-nav]").forEach((btn) => {
      btn.addEventListener("click", () => goTo(btn.getAttribute("data-nav")));
    });

    document.querySelectorAll("[data-export]").forEach((btn) => {
      btn.addEventListener("click", () => exportTableCsv(btn.getAttribute("data-export")));
    });
    document.querySelectorAll("[data-copy]").forEach((btn) => {
      btn.addEventListener("click", () => copyTableSymbols(btn.getAttribute("data-copy"), btn));
    });

    document.querySelectorAll("#chartTfTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!state.selectedSymbol) return;
        const ctf = btn.getAttribute("data-ctf");
        const payload = state.chartDataCache.get(state.selectedSymbol);
        if (payload && payload.timeframes[ctf]) {
          state.chartTf = ctf;
          updateChartTfButtons(payload);
          renderChart(payload);
        }
      });
    });

    ["showEmas", "showLevels", "showTargets", "showCoil", "showPivots", "showRsi"].forEach((id) => {
      document.getElementById(id)?.addEventListener("change", () => {
        renderChartLegend();
        if (!state.selectedSymbol) return;
        const payload = state.chartDataCache.get(state.selectedSymbol);
        if (payload) renderChart(payload);
      });
    });

    ["posCapital", "posRiskPct"].forEach((id) => {
      document.getElementById(id)?.addEventListener("input", () => {
        savePosInputs();
        updatePositionSizeHelper();
      });
    });

    document.getElementById("shotBtn").addEventListener("click", () => {
      if (!state.tvChart || typeof state.tvChart.takeScreenshot !== "function") return;
      const canvas = state.tvChart.takeScreenshot();
      const link = document.createElement("a");
      link.download = `${state.selectedSymbol || "chart"}_${state.chartTf}.png`;
      link.href = canvas.toDataURL("image/png");
      link.click();
    });

    document.getElementById("shareCardBtn")?.addEventListener("click", exportShareCardPng);

    document.getElementById("copyLinkBtn")?.addEventListener("click", async (e) => {
      syncUrlState();
      const btn = e.currentTarget;
      try {
        await navigator.clipboard.writeText(window.location.href);
        const orig = btn.textContent;
        btn.textContent = "Link Copied";
        setTimeout(() => { btn.textContent = orig; }, 1600);
        announce("Copied shareable link");
      } catch (err) {
        announce("Copy failed");
      }
    });

    // Global shortcuts: Ctrl/Cmd+K focuses search, Up/Down/j/k flip charts, Esc closes overlays
    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        const mob = document.getElementById("mobileSearchInput");
        const target = (window.innerWidth <= 960 && mob) ? mob : document.getElementById("searchInput");
        if (target) {
          target.focus();
          target.select();
        }
        return;
      }
      const activeTag = (document.activeElement && document.activeElement.tagName) || "";
      const isTyping = activeTag === "INPUT" || activeTag === "TEXTAREA" || activeTag === "SELECT";
      if (!isTyping && !e.ctrlKey && !e.metaKey && !e.altKey) {
        if (e.key === "ArrowDown" || e.key.toLowerCase() === "j") {
          e.preventDefault();
          stepSymbolSelection(1);
          return;
        }
        if (e.key === "ArrowUp" || e.key.toLowerCase() === "k") {
          e.preventDefault();
          stepSymbolSelection(-1);
          return;
        }
      }
      if (e.key === "Escape") {
        if (!document.getElementById("rulesDrawer")?.classList.contains("hidden")) {
          closeDrawer();
        } else if (!document.getElementById("skippedPopover")?.classList.contains("hidden")) {
          document.getElementById("skippedPopover")?.classList.add("hidden");
          document.getElementById("heroCoverageBtn")?.setAttribute("aria-expanded", "false");
        } else if (!document.getElementById("termPopover")?.classList.contains("hidden")) {
          closeTermPopover();
        } else if (document.getElementById("chartInspectorSection")?.classList.contains("inspector-drawer-open")) {
          closeChartDrawer(false);
        } else if (document.activeElement === document.getElementById("searchInput") || document.activeElement === document.getElementById("mobileSearchInput")) {
          setSearchQuery("");
        }
      }
    });

    // Back button & horizontal swipe-right gesture closes chart drawer
    window.addEventListener("popstate", () => closeChartDrawer(true));
    let touchStartX = null;
    const inspSec = document.getElementById("chartInspectorSection");
    if (inspSec) {
      inspSec.addEventListener("touchstart", (e) => {
        touchStartX = e.touches[0] ? e.touches[0].clientX : null;
      }, { passive: true });
      inspSec.addEventListener("touchend", (e) => {
        if (touchStartX != null && e.changedTouches[0] && e.changedTouches[0].clientX - touchStartX > 90) {
          closeChartDrawer(false);
        }
        touchStartX = null;
      }, { passive: true });
    }
  }

  function syncUrlState() {
    if (!state.urlReady) return;
    try {
      const p = new URLSearchParams();
      if (state.tf && state.tf !== "1d") p.set("tf", state.tf);
      if (state.univ && state.univ !== "ALL") p.set("univ", state.univ);
      if (state.sectorFilter && state.sectorFilter !== "ALL") p.set("sec", state.sectorFilter);
      if (state.tightOnly) p.set("tight", "1");
      if (state.dryVolOnly) p.set("dry", "1");
      if (!state.weeklyOptsOnly) p.set("opts", "0");
      if (state.starredOnly) p.set("star", "1");
      if (state.bestSetups) p.set("best", "1");
      if (state.selectedSymbol) p.set("sym", state.selectedSymbol);
      if (state.chartTf && state.chartTf !== state.tf) p.set("ctf", state.chartTf);
      const q = p.toString();
      const target = q ? `${window.location.pathname}?${q}` : window.location.pathname;
      window.history.replaceState(window.history.state, "", target);
    } catch (e) {}
  }

  function applyUrlParams() {
    try {
      const p = new URLSearchParams(window.location.search);
      const tf = p.get("tf");
      if (tf === "1w" || tf === "1d" || tf === "1h" || tf === "15m") {
        state.tf = tf;
        state.chartTf = tf;
        document.querySelectorAll("#tfTabs .seg-btn").forEach((b) => b.classList.toggle("active", b.getAttribute("data-tf") === tf));
      }
      const ctf = p.get("ctf");
      if (ctf === "1w" || ctf === "1d" || ctf === "1h" || ctf === "15m") state.chartTf = ctf;
      const univ = p.get("univ");
      if (univ === "ALL" || univ === "SP500" || univ === "NDX" || univ === "NYSE" || univ === "NASDAQ") {
        state.univ = univ;
        document.querySelectorAll("#univTabs .univ-item").forEach((b) => b.classList.toggle("active", b.getAttribute("data-univ") === univ));
        document.querySelectorAll("#mobileUnivTabs .seg-btn").forEach((b) => b.classList.toggle("active", b.getAttribute("data-muniv") === univ));
      }
      const sec = p.get("sec");
      if (sec) state.sectorFilter = sec;
      if (p.get("tight") === "1") {
        state.tightOnly = true;
        const el = document.getElementById("tightOnlyToggle");
        if (el) el.checked = true;
      }
      if (p.get("opts") === "0") {
        state.weeklyOptsOnly = false;
        const el = document.getElementById("weeklyOptsToggle");
        if (el) el.checked = false;
      }
      if (p.get("dry") === "1") {
        state.dryVolOnly = true;
        const el = document.getElementById("dryVolOnlyToggle");
        if (el) el.checked = true;
      }
      if (p.get("star") === "1") {
        state.starredOnly = true;
        const el = document.getElementById("starredOnlyToggle");
        if (el) el.checked = true;
      }
      if (p.get("best") === "1") {
        state.bestSetups = true;
        const el = document.getElementById("bestSetupsBtn");
        if (el) {
          el.classList.add("active");
          el.setAttribute("aria-pressed", "true");
        }
      }
      const sym = p.get("sym");
      if (sym) state.selectedSymbol = sym.trim().toUpperCase();
      const view = p.get("view");
      if (view === "signals" || view === "outcomes" || view === "positions" || view === "pullbacks" || view === "momentum") {
        setNavActive(view);
        switchView(view);
      }
    } catch (e) {}
    state.urlReady = true;
  }

  function exportShareCardPng() {
    if (!state.tvChart || typeof state.tvChart.takeScreenshot !== "function" || !state.selectedSymbol) return;
    const chartCanvas = state.tvChart.takeScreenshot();
    const payload = state.chartDataCache.get(state.selectedSymbol);
    const ev = payload?.timeframes?.[state.chartTf]?.eval || null;
    const isLight = state.theme === "light";

    const cw = Math.max(chartCanvas.width || 960, 820);
    const ch = chartCanvas.height || 450;
    const pad = 28;
    const headH = 82;
    const metricsH = 74;
    const footH = 44;
    const outW = cw + pad * 2;
    const outH = headH + ch + metricsH + footH + pad * 2;

    const c = document.createElement("canvas");
    c.width = outW;
    c.height = outH;
    const ctx = c.getContext("2d");
    if (!ctx) return;

    const bg = isLight ? "#f4f0e8" : "#101010";
    const card = isLight ? "#ffffff" : "#1d1d1b";
    const ink = isLight ? "#111111" : "#f4f0e8";
    const muted = isLight ? "#5f5b52" : "#9f9a8e";
    const edge = isLight ? "#111111" : "#3e3d37";

    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, outW, outH);

    ctx.fillStyle = card;
    ctx.strokeStyle = edge;
    ctx.lineWidth = 3;
    ctx.fillRect(pad, pad, cw, headH);
    ctx.strokeRect(pad, pad, cw, headH);

    ctx.fillStyle = "#ffd84d";
    ctx.fillRect(pad + 14, pad + 16, 10, headH - 32);

    ctx.fillStyle = ink;
    ctx.font = "800 28px 'Plus Jakarta Sans', sans-serif";
    const tagTxt = ev ? (ev.is_tight_coil ? "TIGHT COIL" : "WIDE COIL") : "CHART";
    const statusTxt = ev ? (ev.status_label || (ev.passed_required ? "BREAKOUT" : "WATCHLIST")).toUpperCase() : "";
    ctx.fillText(`${state.selectedSymbol}  ·  ${state.chartTf.toUpperCase()}  ·  ${tagTxt}`, pad + 36, pad + 42);

    ctx.fillStyle = muted;
    ctx.font = "600 14px 'JetBrains Mono', monospace";
    const sub = ev
      ? `${payload.universe || "US"}  |  ${ev.sector || "Other"}  |  ${statusTxt}  |  ${state.summary?.generated_at_et || ""}`
      : (state.summary?.generated_at_et || "");
    ctx.fillText(sub, pad + 36, pad + 66);

    const chartY = pad + headH + 10;
    ctx.drawImage(chartCanvas, pad, chartY, cw, ch);
    ctx.strokeStyle = edge;
    ctx.lineWidth = 2;
    ctx.strokeRect(pad, chartY, cw, ch);

    const metY = chartY + ch + 10;
    ctx.fillStyle = card;
    ctx.fillRect(pad, metY, cw, metricsH);
    ctx.strokeRect(pad, metY, cw, metricsH);

    const cells = ev
      ? [
          ["CLOSE", fmtNum(ev.close)],
          ["TRIGGER / STOP", `${fmtNum(ev.breakout_level)} / ${fmtNum(ev.stop)}`],
          ["2R / 3R", `${fmtNum(ev.target_2r)} / ${fmtNum(ev.target_3r)}`],
          ["RISK%", `${fmtNum(ev.risk_pct)}%`],
          ["RSI(14)", fmtNum(ev.rsi14, 1)],
          ["RS SPY / 52W", `${ev.rs_spy_pct != null ? `${fmtNum(ev.rs_spy_pct)}%` : "-"} / ${ev.pct_from_52w_high != null ? `${fmtNum(ev.pct_from_52w_high)}%` : "-"}`],
        ]
      : [["SYMBOL", state.selectedSymbol]];
    const cellW = cw / cells.length;
    cells.forEach(([k, v], i) => {
      const cx = pad + i * cellW + 14;
      ctx.fillStyle = muted;
      ctx.font = "700 11px 'JetBrains Mono', monospace";
      ctx.fillText(k, cx, metY + 26);
      ctx.fillStyle = ink;
      ctx.font = "800 15px 'JetBrains Mono', monospace";
      ctx.fillText(v, cx, metY + 52);
    });

    const footY = metY + metricsH + 12;
    ctx.fillStyle = "#ffd84d";
    ctx.fillRect(pad, footY, cw, footH - 8);
    ctx.strokeStyle = "#111111";
    ctx.strokeRect(pad, footY, cw, footH - 8);
    ctx.fillStyle = "#111111";
    ctx.font = "800 14px 'JetBrains Mono', monospace";
    ctx.fillText("US TIGHT-COIL SCREENER   ·   Educational only, not financial advice", pad + 16, footY + 23);

    const link = document.createElement("a");
    link.download = `${state.selectedSymbol}_${state.chartTf}_tightcoil_card.png`;
    link.href = c.toDataURL("image/png");
    link.click();
    announce(`Downloaded ${state.selectedSymbol} share card PNG`);
  }

  function summaryVersion(summary) {
    return summary ? String(summary.generated_at_utc || summary.generated_iso || summary.generated_at_et || "") : "";
  }

  // After a poll brings data from a newer scan, re-fetch the open chart in place (no skeleton flash).
  // If the new scan has no chart file for this symbol, keep showing the previous chart.
  async function refreshSelectedChart() {
    const symbol = state.selectedSymbol;
    if (!symbol) return;
    try {
      const resp = await fetch(`data/charts/${safeFilename(symbol)}.json`, { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const payload = await resp.json();
      state.chartDataCache.set(symbol, payload);
      if (state.selectedSymbol !== symbol) return;
      if (!payload.timeframes[state.chartTf]) {
        const available = Object.keys(payload.timeframes || {});
        if (available.length) state.chartTf = available[0];
      }
      updateChartTfButtons(payload);
      renderChart(payload);
    } catch (err) {
      // Keep the chart already on screen.
    }
  }

  async function loadSummary(isPoll) {
    const errEl = document.getElementById("loadErrorBanner");
    try {
      const resp = await fetch("data/summary.json", { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const prevVersion = summaryVersion(state.summary);
      state.summary = await resp.json();
      const newScan = Boolean(prevVersion) && summaryVersion(state.summary) !== prevVersion;
      let keptChart = null;
      if (newScan) {
        // Charts cached from the previous scan are stale; keep the open one until its refresh lands.
        keptChart = state.selectedSymbol ? state.chartDataCache.get(state.selectedSymbol) : null;
        state.chartDataCache.clear();
        if (keptChart) state.chartDataCache.set(state.selectedSymbol, keptChart);
      }
      try {
        if (state.summary.generated_at_et) localStorage.setItem(LAST_GOOD_KEY, state.summary.generated_at_et);
      } catch (e) {}
      errEl?.classList.add("hidden");
      renderTopAndHero();
      renderTables();
      if (newScan && keptChart) {
        refreshSelectedChart();
      } else if (state.selectedSymbol && !state.chartDataCache.has(state.selectedSymbol)) {
        selectSymbol(state.selectedSymbol, state.chartTf, false);
      }
      renderSignalsLog();
      renderOutcomesView();
      checkBreakoutNotifications(Boolean(isPoll));
    } catch (err) {
      let lastGood = "";
      try { lastGood = localStorage.getItem(LAST_GOOD_KEY) || ""; } catch (e) {}
      if (!isPoll) {
        document.getElementById("statusPills").innerHTML = '<span class="pill pill-stale-danger">Data Unavailable</span>';
        const hm = document.getElementById("heroMarketStatus");
        const hl = document.getElementById("heroLastScan");
        const hc = document.getElementById("heroCoverageText");
        const hp = document.getElementById("heroMarketPillText");
        const hf = document.getElementById("heroFreshPill");
        const mkt = getEtClock().marketOpen ? "Market Open" : "Market Closed";
        if (hm) hm.textContent = mkt;
        if (hp) hp.textContent = mkt;
        if (hf) hf.textContent = "Data unavailable";
        if (hl) hl.textContent = lastGood || "-";
        if (hc) hc.textContent = "Unavailable";
        const kpi = document.getElementById("kpiGrid");
        if (kpi) kpi.innerHTML = "";
        ["breakoutCount", "watchlistCount", "nearMissCount", "signalsCount"].forEach((id) => {
          const el = document.getElementById(id);
          if (el) el.textContent = "0";
        });
        destroyChart();
        const chartEl = document.getElementById("tvChart");
        if (chartEl) chartEl.innerHTML = '<div class="empty-state-box" style="margin:24px;">Chart data unavailable until summary.json loads.</div>';
      }
      if (errEl) {
        errEl.classList.remove("hidden");
        errEl.innerHTML = `<div><strong>Failed to load summary.json (${esc(err.message)})</strong>${lastGood ? `<div class="hint">Last good data: ${esc(lastGood)}</div>` : ""}</div><button type="button" class="btn-outline" id="retryLoadBtn">Retry</button>`;
        document.getElementById("retryLoadBtn")?.addEventListener("click", () => loadSummary(false));
      }
      announce(`Failed to load summary.json: ${err.message}`);
    }
  }

  async function init() {
    loadPosInputs();
    loadStarred();
    loadPositions();
    try {
      state.notifyEnabled = localStorage.getItem(NOTIFY_STORAGE_KEY) === "on" && typeof Notification !== "undefined" && Notification.permission === "granted";
    } catch (e) {}
    syncNotifyBtn();
    applyTheme(readSavedTheme(), false);
    wireControls();
    wirePositions();
    enhanceTabs();
    applyUrlParams();
    renderChartLegend();
    await loadSummary(false);
    setInterval(() => loadSummary(true), 5 * 60 * 1000);
  }

  init();
})();
