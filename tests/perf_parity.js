/* Compares tools/perf_engine.js with tools/perf_stats.py on the synthetic fixture.
 * node tests/perf_parity.js <expected.json>   (expected.json is written by tests/test_portfolio_perf.py) */
const fs = require("fs"), path = require("path");
const E = require(path.join(__dirname, "..", "tools", "perf_engine.js"));
const exp = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), dir = path.join(__dirname, "fixtures", "portfolio_perf");
const S = {};
for (const n of ["nav", "benchmarks", "trades", "positions"]) { const x = E.load(fs.readFileSync(path.join(dir, n + ".csv"), "utf8")); if (x.kind !== n) throw new Error(n + " read as " + x.kind); S[n] = x.rows; }
const bad = [];
function cmp(a, b, at) {
  if (a === null || a === undefined || b === null || b === undefined) { if ((a ?? null) !== (b ?? null)) bad.push(`${at}: py ${a} js ${b}`); return; }
  if (typeof a === "number") { if (Math.abs(a - b) > 1e-8 * Math.max(1, Math.abs(a))) bad.push(`${at}: py ${a} js ${b}`); return; }
  if (typeof a === "object") { for (const k of new Set([...Object.keys(a), ...Object.keys(b)])) cmp(a[k], b[k], at + "." + k); return; }
  if (a !== b) bad.push(`${at}: py ${a} js ${b}`);
}
const ords = E.orders(E.onOldestLots(S.trades, S.positions));
for (const c of exp.cases) {
  const r = E.core(S.nav, S.benchmarks, c.start, c.end, c.key);
  cmp(c.core, r, `core ${c.start}..${c.end} ${c.key}`);
  cmp(c.trading, E.trading(ords, c.start, c.end, r.avg_nav_gbp), `trading ${c.start}..${c.end}`);
  cmp(c.rolling, E.rolling(S.nav, S.benchmarks, c.start, c.end, c.key), `rolling ${c.start}`);
  const s = E.series(S.nav, S.benchmarks, c.start, c.end, c.key); cmp(c.monthly, E.monthly(s.dates, s.levels), `monthly ${c.start}`);
}
for (const [end, w, start] of exp.window_starts) cmp(start, E.windowStart(end, w, "2024-01-01"), `window ${end} ${w}`);
cmp(exp.cone, E.cone(exp.cone_input, 20), "cone"); cmp(exp.version, E.CALC_VERSION, "version");
if (bad.length) { console.error(bad.slice(0, 20).join("\n")); console.error(`${bad.length} difference(s)`); process.exit(1); }
console.log(`ok: ${exp.cases.length} windows agree`);
