/* Portfolio statistics in the browser: the JavaScript twin of on_oldest_lots(), core(), trading(), rolling() and
 * cone() in tools/perf_stats.py, so dropped CSVs work with no server. Definitions are documented there. Change both
 * together and bump CALC_VERSION; tests/perf_parity.js compares them on tests/fixtures/portfolio_perf/. */
const PerfEngine = (() => {
  "use strict";
  const CALC_VERSION = "2", ANN = 260;
  const BENCHES = { spy_gbp: "SPY (GBP)", vwrp: "VWRP.L", qqq_gbp: "QQQ (GBP)", mix_60_40: "60/40" };
  const HEADERS = {
    trades: ["trade_id", "trade_time", "symbol", "side", "net_gbp", "realized_pnl_gbp"],
    nav: ["date", "nav_gbp", "twr_index", "flow_gbp"],
    positions: ["date", "symbol", "value_gbp", "weight"],
    benchmarks: ["date", "spy_gbp", "sonia_pct"],
    stats_history: ["as_of", "window", "metric", "value"],
    sync_log: ["run_utc", "trades_added", "nav_last_date"],
  };
  const KEYS = { trades: ["trade_id"], nav: ["date"], positions: ["date", "symbol"], benchmarks: ["date"],
    stats_history: ["as_of", "window", "metric"], sync_log: ["run_utc"] };
  const SORT = { trades: ["trade_time", "trade_id"] };
  const TEXT = new Set(["trade_id", "trade_time", "order_id", "symbol", "company_name", "yahoo", "theme", "sec_type", "side",
    "currency", "exchange", "order_type", "first_seen_utc", "date", "updated_utc", "asset_class", "taken_utc", "as_of",
    "window", "metric", "benchmark", "calc_version", "run_utc", "trades_covered_to", "nav_last_date", "positions_date", "warnings"]);

  // ---- CSV
  function parseCSV(text) {
    const rows = []; let row = [], cell = "", q = false;
    text = text.replace(/^\uFEFF/, "");
    for (let i = 0; i < text.length; i++) {
      const c = text[i];
      if (q) { if (c === '"') { if (text[i + 1] === '"') { cell += '"'; i++; } else q = false; } else cell += c; }
      else if (c === '"') q = true;
      else if (c === ",") { row.push(cell); cell = ""; }
      else if (c === "\n" || c === "\r") { if (c === "\r" && text[i + 1] === "\n") i++; row.push(cell); rows.push(row); row = []; cell = ""; }
      else cell += c;
    }
    if (cell !== "" || row.length) { row.push(cell); rows.push(row); }
    return rows.filter(r => r.length > 1 || r[0] !== "");
  }
  /** {kind, rows} for one of the portfolio_data files, recognised by its columns, not its name. */
  function load(text) {
    const raw = parseCSV(text), head = raw[0] || [];
    const kind = Object.keys(HEADERS).find(k => HEADERS[k].every(h => head.includes(h)));
    if (!kind) throw new Error("not one of the portfolio_data CSV files (unrecognised columns)");
    const rows = raw.slice(1).map((r, n) => {
      if (r.length !== head.length) throw new Error(`${kind}: row ${n + 2} has ${r.length} columns, expected ${head.length}`);
      const o = {};
      head.forEach((h, i) => {
        if (TEXT.has(h)) { o[h] = r[i]; return; }
        const v = r[i] === "" ? null : Number(r[i]);
        if (v !== null && !Number.isFinite(v)) throw new Error(`${kind}: row ${n + 2} has a non-numeric ${h}`);
        o[h] = v;
      });
      return o;
    });
    return { kind, rows: merge(kind, rows) };
  }
  function merge(kind, rows) {
    const seen = new Map();
    for (const r of rows) seen.set(KEYS[kind].map(k => r[k]).join("\u0001"), r);
    const s = SORT[kind] || KEYS[kind];
    return [...seen.values()].sort((a, b) => { for (const k of s) if (a[k] !== b[k]) return a[k] < b[k] ? -1 : 1; return 0; });
  }

  // ---- helpers
  const day = s => Date.UTC(+s.slice(0, 4), +s.slice(5, 7) - 1, +s.slice(8, 10)) / 864e5;
  const weekday = s => { const w = new Date(day(s) * 864e5).getUTCDay(); return w > 0 && w < 6; };
  const ok = x => typeof x === "number" && Number.isFinite(x);
  const div = (a, b) => ok(a) && ok(b) && b !== 0 ? a / b : null;
  const sum = v => v.reduce((a, b) => a + b, 0), mean = v => sum(v) / v.length;
  const sd = v => { if (v.length < 2) return null; const m = mean(v); return Math.sqrt(sum(v.map(x => (x - m) ** 2)) / (v.length - 1)); };
  const median = v => { const s = [...v].sort((a, b) => a - b), n = s.length; return !n ? null : n % 2 ? s[(n - 1) / 2] : (s[n / 2 - 1] + s[n / 2]) / 2; };
  const quantile = (v, q) => { const s = [...v].sort((a, b) => a - b), h = (s.length - 1) * q, i = Math.floor(h); return s[i] + (h - i) * (s[Math.min(i + 1, s.length - 1)] - s[i]); };
  const cov = (a, b) => { const x = mean(a), y = mean(b); return sum(a.map((v, i) => (v - x) * (b[i] - y))); };
  const daysBetween = (a, b) => (Date.parse(b) - Date.parse(a)) / 864e5;

  // ---- orders
  /** Trades with realised P&L restated on the oldest shares where the broker priced a sell at the average cost of the
   *  shares held. The rule and its reasons are in tools/lot_pricing.py. */
  function onOldestLots(trades, positions) {
    const num = v => ok(v) ? v : 0, tol = x => 1e-6 * Math.max(1, Math.abs(x));
    const push = (m, k, v) => (m.has(k) ? m.get(k) : m.set(k, []).get(k)).push(v);
    const fills = merge("trades", trades).filter(r => r.sec_type === "STK" && ["BUY", "SELL"].includes(r.side) && r.trade_time && r.size
      && (ok(r.net_amount) || ok(r.net_gbp))).map(r => {
      const buy = r.side === "BUY", net = Math.abs(num(r.net_amount)) || Math.abs(num(r.net_gbp));
      // On a line in euros the recorded tax is the French, Italian or Spanish one, which the broker charges apart from the trade.
      const tax = r.currency === "EUR" && String(r.exchange).toUpperCase() !== "SEHK" ? 0 : Math.abs(num(r.transfer_tax));
      return { r, buy, net, q: r.size, px: (net + (buy ? 1 : -1) * (Math.abs(num(r.commission)) + tax)) / r.size };
    });
    const day = (positions || []).reduce((a, r) => r.date > a ? r.date : a, ""), held = new Map((positions || []).filter(r => r.date === day).map(r => [r.symbol, r]));
    const taken = [...held.values()].map(r => r.taken_utc).find(Boolean);
    const seen = r => held.size > 0 && (taken ? r.trade_time <= taken : r.trade_time.slice(0, 10) <= day);
    const run = new Map(), low = new Map(), at = new Map(), lots = new Map(), atSnap = new Map(), sells = new Map();
    for (const { r, buy, q } of fills) {
      const s = r.symbol, n = (run.get(s) || 0) + (buy ? q : -q);
      run.set(s, n); low.set(s, Math.min(low.get(s) || 0, n));
      if (seen(r)) at.set(s, n);
    }
    for (const s of run.keys()) {
      const o = Math.max(-low.get(s), held.size ? (held.has(s) ? held.get(s).qty : 0) - (at.get(s) || 0) : 0);
      if (o > tol(o)) push(lots, s, { q: o, cost: null });
    }
    for (const { r, buy, q, px, net } of fills) {
      if (buy) push(lots, r.symbol, { q, cost: px });
      const queue = lots.get(r.symbol) || [];
      if (!buy) {
        const id = r.order_id || r.trade_id;
        if (!sells.has(id)) {
          const total = sum(queue.map(l => l.q)), known = queue.length > 0 && total + tol(total) >= q && queue.every(l => l.cost !== null);
          sells.set(id, { symbol: r.symbol, avg: known ? sum(queue.map(l => l.q * l.cost)) / total : null, pnl: new Map(), broker: 0, net: 0, average: 0, checked: true });
        }
        const o = sells.get(id); let left = q, pnl = 0, unknown = 0;
        while (left > tol(q) && queue.length) {
          const l = queue[0], take = Math.min(l.q, left);
          if (l.cost === null) unknown += take; else pnl += take * (px - l.cost);
          l.q -= take; left -= take;
          if (l.q <= tol(take)) queue.shift();
        }
        o.pnl.set(r.trade_id, pnl); o.broker += num(r.realized_pnl); o.net += net;
        o.average += o.avg === null ? 0 : q * (px - o.avg);
        o.checked = o.checked && ok(r.realized_pnl) && unknown <= tol(q);
      }
      if (seen(r)) atSnap.set(r.symbol, queue.map(l => ({ ...l })));
    }
    const otherLots = p => {
      const queue = atSnap.get(p.symbol) || [], q = sum(queue.map(l => l.q));
      if (!queue.length || !ok(p.avg_price) || queue.some(l => l.cost === null) || q <= tol(q) || Math.abs(q - p.qty) > tol(p.qty)) return false;
      return Math.abs(sum(queue.map(l => l.q * l.cost)) / q - p.avg_price) > Math.max(0.001, 1e-4 * Math.abs(p.avg_price));
    };
    const fixed = new Map();
    for (const o of sells.values()) {
      const ties = v => Math.abs(v - o.broker) <= Math.max(1, 0.002 * o.net);
      if (!o.checked || o.avg === null || ties(sum([...o.pnl.values()])) || !ties(o.average)) continue;
      if (held.has(o.symbol) && otherLots(held.get(o.symbol))) continue;
      for (const [id, v] of o.pnl) fixed.set(id, v);
    }
    return trades.map(r => fixed.has(r.trade_id) ? { ...r, realized_pnl: fixed.get(r.trade_id),
      realized_pnl_gbp: ok(r.fx_to_gbp) ? fixed.get(r.trade_id) * r.fx_to_gbp : null } : r);
  }
  function orders(trades) {
    const by = new Map();
    for (const r of trades) {
      if (r.sec_type === "CASH") continue;
      const k = [r.order_id, r.symbol, r.side].join("\u0001");
      if (!by.has(k)) by.set(k, { time: r.trade_time, symbol: r.symbol, name: r.company_name, theme: r.theme, side: r.side, size: 0,
        net_gbp: 0, commission_gbp: 0, pnl_gbp: 0, currency: r.currency, converted: true });
      const o = by.get(k);
      if (r.trade_time < o.time) o.time = r.trade_time;
      o.size += r.size;
      if (!ok(r.net_gbp)) { o.converted = false; continue; }
      o.net_gbp += r.net_gbp; o.commission_gbp += r.commission_gbp; o.pnl_gbp += r.realized_pnl_gbp;
    }
    const cmp = (a, b) => a < b ? -1 : a > b ? 1 : 0;
    const out = [...by.values()].sort((a, b) => cmp(a.time, b.time) || cmp(a.symbol, b.symbol) || cmp(a.side, b.side));
    const lots = {};
    for (const o of out) {
      const q = lots[o.symbol] || (lots[o.symbol] = []);
      o.hold_days = null; o.is_close = false; o.ret = null;
      if (o.side === "BUY") { q.push([o.size, o.time]); continue; }
      let left = o.size, acc = 0;
      while (left > 1e-9 && q.length) {
        const take = Math.min(left, q[0][0]);
        acc += take * daysBetween(q[0][1], o.time); left -= take; q[0][0] -= take;
        if (q[0][0] <= 1e-9) q.shift();
      }
      if (left <= 1e-9 && o.size > 0) o.hold_days = acc / o.size;
      o.is_close = o.pnl_gbp !== 0;
      o.ret = div(o.pnl_gbp, o.net_gbp - o.pnl_gbp);
    }
    return out;
  }
  function wilson(k, n) {
    if (!n) return [null, null];
    const z = 1.959963984540054, p = k / n, d = 1 + z * z / n, m = (p + z * z / (2 * n)) / d;
    const h = z * Math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d;
    return [m - h, m + h];
  }
  const BUCKETS = [["same day", 0.999], ["1-7 days", 7], ["8-30 days", 30], ["31-90 days", 90], ["over 90 days", Infinity]];
  const bucket = h => h === null ? "unknown" : BUCKETS.find(b => h <= b[1])[0];
  function group(closes, key) {
    const g = {};
    for (const o of closes) {
      const k = key(o), r = Object.hasOwn(g, k) ? g[k] : (g[k] = { n: 0, wins: 0, pnl_gbp: 0 });
      r.n++; r.wins += o.pnl_gbp > 0 ? 1 : 0; r.pnl_gbp += o.pnl_gbp;
    }
    return g;
  }
  function trading(ords, start, end, avgNav, rebuyDays = 7) {
    const inW = o => o.time.slice(0, 10) >= start && o.time.slice(0, 10) <= end;
    const w = ords.filter(inW), closes = w.filter(o => o.is_close);
    const wins = closes.filter(o => o.pnl_gbp > 0).map(o => o.pnl_gbp), losses = closes.filter(o => o.pnl_gbp < 0).map(o => -o.pnl_gbp);
    const gw = sum(wins), gl = sum(losses), n = closes.length;
    let run = 0, best = 0, worst = 0;
    for (const o of closes) {
      const up = o.pnl_gbp > 0;
      run = up && run >= 0 ? run + 1 : up ? 1 : run <= 0 ? run - 1 : -1;
      best = Math.max(best, run); worst = Math.min(worst, run);
    }
    const buys = sum(w.filter(o => o.side === "BUY").map(o => o.net_gbp)), sells = sum(w.filter(o => o.side === "SELL").map(o => o.net_gbp));
    const lastLoss = new Map(); let rebuys = 0;
    for (const o of ords) {
      if (o.is_close && o.pnl_gbp < 0) lastLoss.set(o.symbol, o.time);
      else if (o.side === "BUY" && lastLoss.has(o.symbol)) {
        const t = lastLoss.get(o.symbol); lastLoss.delete(o.symbol);
        if (daysBetween(t, o.time) <= rebuyDays && inW(o)) rebuys++;
      }
    }
    const [lo, hi] = wilson(wins.length, n), hold = s => median(closes.filter(o => s * o.pnl_gbp > 0 && o.hold_days !== null).map(o => o.hold_days));
    const aw = div(gw, wins.length), al = div(gl, losses.length);
    return { orders: w.length, buys: w.filter(o => o.side === "BUY").length, sells: w.filter(o => o.side === "SELL").length, closes: n,
      unconverted_orders: w.filter(o => !o.converted).length, realized_gbp: gw - gl, win_rate: div(wins.length, n), win_rate_lo: lo,
      win_rate_hi: hi, gross_win_gbp: gw, gross_loss_gbp: gl, profit_factor: div(gw, gl), avg_win_gbp: aw, avg_loss_gbp: al,
      payoff: div(aw, al), expectancy_gbp: div(gw - gl, n), largest_win_gbp: wins.length ? Math.max(...wins) : null,
      largest_loss_gbp: losses.length ? Math.max(...losses) : null, win_streak: best, loss_streak: -worst + 0,
      top5_win_share: div(sum([...wins].sort((a, b) => b - a).slice(0, 5)), gw), median_hold_win: hold(1), median_hold_loss: hold(-1),
      hold_unknown: closes.filter(o => o.hold_days === null).length, rebuys_after_loss: rebuys,
      commission_gbp: sum(w.map(o => o.commission_gbp)), bought_gbp: buys, sold_gbp: sells, turnover: div(Math.min(buys, sells), avgNav),
      by_symbol: group(closes, o => o.symbol), by_theme: group(closes, o => o.theme), by_month: group(closes, o => o.time.slice(0, 7)),
      by_hold: group(closes, o => bucket(o.hold_days)) };
  }

  // ---- returns and risk
  function windowStart(end, name, first) {
    if (name === "ALL") return first;
    if (name === "YTD") return end.slice(0, 4) + "-01-01";
    const months = { "1M": 1, "3M": 3, "6M": 6, "1Y": 12 }[name], t = +end.slice(0, 4) * 12 + +end.slice(5, 7) - 1 - months;
    const y = Math.floor(t / 12), m = t - 12 * y, last = new Date(Date.UTC(y, m + 1, 0)).getUTCDate();
    return `${y}-${String(m + 1).padStart(2, "0")}-${String(Math.min(+end.slice(8, 10), last)).padStart(2, "0")}`;
  }
  function drawdownPath(lv) { let p = -Infinity; return lv.map(x => { p = Math.max(p, x); return x / p - 1; }); }
  function drawdownTable(dates, lv, top = 5) {
    const out = []; let pi = 0, cur = null;
    lv.forEach((x, i) => {
      if (x >= lv[pi]) {
        if (cur) { cur.recovered = dates[i]; cur.days = day(dates[i]) - day(cur.peak); out.push(cur); cur = null; }
        pi = i; return;
      }
      const dd = x / lv[pi] - 1;
      if (!cur) cur = { peak: dates[pi], trough: dates[i], recovered: null, depth: dd, days: null };
      else if (dd < cur.depth) { cur.depth = dd; cur.trough = dates[i]; }
    });
    if (cur) { cur.days = day(dates[dates.length - 1]) - day(cur.peak); out.push(cur); }
    return out.sort((a, b) => a.depth - b.depth).slice(0, top);
  }
  function xirr(flows) {
    const t0 = day(flows[0][0]), pts = flows.map(([d, a]) => [(day(d) - t0) / 365, a]), f = r => sum(pts.map(([t, a]) => a / (1 + r) ** t));
    let lo = -0.9999, hi = 10;
    if (f(lo) * f(hi) > 0) return null;
    for (let i = 0; i < 200; i++) { const m = (lo + hi) / 2; if (f(lo) * f(m) <= 0) hi = m; else lo = m; }
    return (lo + hi) / 2;
  }
  function moments(x) {
    const m = mean(x), s2 = mean(x.map(v => (v - m) ** 2));
    if (x.length < 3 || s2 <= 0) return [null, null];
    return [mean(x.map(v => (v - m) ** 3)) / s2 ** 1.5, mean(x.map(v => (v - m) ** 4)) / s2 ** 2 - 3];
  }
  function series(nav, bench, start, end, key) {
    let rows = nav.filter(r => r.date <= end), i0 = 0;
    rows.forEach((r, i) => { if (r.date < start) i0 = i; });
    rows = rows.slice(i0);
    const b = new Map((bench || []).map(r => [r.date, r])), get = (d, c) => { const r = b.get(d); return r && ok(r[c]) ? r[c] : null; };
    const wk = rows.filter(r => weekday(r.date));
    const out = { dates: rows.map(r => r.date), levels: rows.map(r => r.twr_index), nav: rows.map(r => r.nav_gbp),
      flows: rows.slice(1).filter(r => r.flow_gbp).map(r => [r.date, r.flow_gbp]), blevels: rows.map(r => get(r.date, key)),
      rdates: [], r: [], b: [], rf: [] };
    for (let i = 1; i < wk.length; i++) {
      const p = wk[i - 1], q = wk[i], pb = get(p.date, key), qb = get(q.date, key);
      out.rdates.push(q.date); out.r.push(q.twr_index / p.twr_index - 1); out.b.push(pb && qb ? qb / pb - 1 : null);
      out.rf.push((get(p.date, "sonia_pct") || 0) / 100 * (day(q.date) - day(p.date)) / 365);
    }
    return out;
  }
  function monthly(dates, lv) {
    const out = {}; let base = lv[0], last = null;
    dates.forEach((d, i) => { const m = d.slice(0, 7); if (last && m !== last[0]) base = last[1]; out[m] = lv[i] / base - 1; last = [m, lv[i]]; });
    if (dates.length > 1 && dates[0].slice(0, 7) !== dates[1].slice(0, 7)) delete out[dates[0].slice(0, 7)];
    return out;
  }
  function core(nav, bench, start, end, key) {
    const s = series(nav, bench, start, end, key), lv = s.levels, r = s.r, rf = s.rf;
    if (lv.length < 2) return { days: 0, n: 0 };
    const e = lv.length - 1, days = day(s.dates[e]) - day(s.dates[0]), total = lv[e] / lv[0] - 1, dd = drawdownPath(lv), A = Math.sqrt(ANN);
    const k = Math.max(1, Math.ceil(0.05 * dd.length - 1e-9)), net = sum(s.flows.map(f => f[1]));
    const out = { base_date: s.dates[0], end_date: s.dates[e], days, n: r.length, return: total,
      cagr: days >= 365 ? (1 + total) ** (365 / days) - 1 : null, pnl_gbp: s.nav[e] - s.nav[0] - net, net_flows_gbp: net,
      max_drawdown: Math.min(...dd), drawdown: dd[e], ulcer: Math.sqrt(mean(dd.map(x => x * x))),
      cdar95: mean([...dd].sort((a, b) => a - b).slice(0, k)), drawdowns: drawdownTable(s.dates, lv), avg_nav_gbp: mean(s.nav) };
    const irr = xirr([[s.dates[0], -s.nav[0]], ...s.flows.map(([d, a]) => [d, -a]), [s.dates[e], s.nav[e]]]);
    out.mwr = irr === null ? null : (1 + irr) ** (days / 365) - 1;
    out.calmar = div(out.cagr, -out.max_drawdown);
    const ex = r.map((x, i) => x - rf[i]);
    if (r.length > 1) {
      const v5 = quantile(r, 0.05), [sk, ku] = moments(r), down = Math.sqrt(mean(ex.map(x => Math.min(x, 0) ** 2)));
      Object.assign(out, { vol: sd(r) * A, downside_dev: down * A, sharpe: div(mean(ex) * A, sd(ex)), sortino: div(mean(ex) * A, down),
        omega: div(sum(ex.filter(x => x > 0)), -sum(ex.filter(x => x < 0))), var95: -v5, cvar95: -mean(r.filter(x => x <= v5 + 1e-15)),
        skew: sk, kurtosis: ku, best_day: Math.max(...r), worst_day: Math.min(...r), positive_days: r.filter(x => x > 0).length / r.length });
    }
    if (r.length > 2 && s.b.every(x => x !== null)) {
      const b = s.b, bx = b.map((x, i) => x - rf[i]), act = r.map((x, i) => x - b[i]), beta = div(cov(bx, ex), cov(bx, bx)), te = sd(act) * A;
      const up = b.map((x, i) => [x, r[i]]).filter(p => p[0] > 0), dn = b.map((x, i) => [x, r[i]]).filter(p => p[0] < 0), bt = s.blevels[e] / s.blevels[0] - 1;
      const cap = v => v.length ? div(mean(v.map(p => p[1])), mean(v.map(p => p[0]))) : null;
      Object.assign(out, { bench_return: bt, excess: total - bt, bench_vol: sd(b) * A, bench_max_drawdown: Math.min(...drawdownPath(s.blevels)),
        bench_sharpe: div(mean(bx) * A, sd(bx)), beta, alpha: beta === null ? null : (mean(ex) - beta * mean(bx)) * ANN,
        correlation: div(cov(r, b), Math.sqrt(cov(r, r) * cov(b, b))), tracking_error: te, information_ratio: div(mean(act) * ANN, te),
        up_capture: cap(up), down_capture: cap(dn) });
    }
    return out;
  }
  function rolling(nav, bench, start, end, key, n = 63) {
    const s = series(nav, bench, "0000-00-00", end, key), out = { dates: [], vol: [], sharpe: [], beta: [] }, A = Math.sqrt(ANN);
    for (let i = n; i <= s.r.length; i++) {
      if (s.rdates[i - 1] < start) continue;
      const x = s.r.slice(i - n, i), f = s.rf.slice(i - n, i), y = s.b.slice(i - n, i), ex = x.map((v, j) => v - f[j]);
      const has = y.every(v => v !== null), bx = has ? y.map((v, j) => v - f[j]) : null;
      out.dates.push(s.rdates[i - 1]); out.vol.push(sd(x) * A); out.sharpe.push(div(mean(ex) * A, sd(ex)));
      out.beta.push(has ? div(cov(bx, ex), cov(bx, bx)) : null);
    }
    return out;
  }
  function cone(before, n) {
    const g = before.map(Math.log1p), mu = mean(g), s = sd(g), z = 1.6448536269514722;
    return Array.from({ length: n + 1 }, (_, i) => ({ mid: Math.exp(mu * i), lo: Math.exp(mu * i - z * s * Math.sqrt(i)), hi: Math.exp(mu * i + z * s * Math.sqrt(i)) }));
  }
  return { CALC_VERSION, ANN, BENCHES, BUCKETS, parseCSV, load, merge, onOldestLots, orders, trading, windowStart, series, core, rolling, cone, monthly, drawdownPath, drawdownTable };
})();
if (typeof module !== "undefined") module.exports = PerfEngine;
