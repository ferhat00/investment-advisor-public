"""Systematic universe screen (G-14b): a monthly, rules-based source of ideas that is not user-prompted.

Every committee run so far starts from a user prompt. This tool scores a curated universe of ISA-eligible
large caps (config/universe.json) with the EXISTING composites, ranks it, and writes a queue of the top N
names not already held:

  factor composite  : quant_factors.zscore_vs_peers  (mean z of momentum, FCF yield, ROE, growth, -vol),
                      fed by quant_factors.stock_factors
  quality composite : quality_tools.qmj_peers         (mean z of GP/A, cash-based OP, ROE, ROCE, -leverage,
                      -net issuance), fed by quality_tools._profit_legs

Each composite is re-standardised across the whole universe (z, winsorised at +/-3) and the two are blended
50/50 into `screen_score`. Nothing here re-implements a factor; the screen only orchestrates, ranks and flags.

Cadence: run monthly (.github/workflows/screen-monthly.yml; backtest of its legs, price-only and point-in-time fundamental: tools/screen_backtest.py), `python tools/universe_screen.py run --book theses/<run>/portfolio_context.json`.
The queue feeds a committee run tagged `Source: screen` (scaffold it with `run_scaffold.py <ID> --source screen`;
`decision_log.py new --from-run` then writes the `- Source: screen` line). A screen
rank is NOT a recommendation: it says a name is worth the committee's time, nothing about the call or the size.

Usage:
  python tools/universe_screen.py run [--universe config/universe.json] [--top 10] [--book <portfolio_context.json>]
                                      [--asof YYYY-MM-DD] [--out-dir audits] [--limit N]
  python tools/universe_screen.py show audits/universe_screen-<asof>.json

Missing data never crashes the screen: a name that cannot be scored drops out with a `gaps` entry and coverage
(n scored / n universe) is reported. The audit holds ranks, z-scores, regions and tickers only: no prices.
Data access is injectable (`fetch_factors`, `fetch_quality`) so tests run offline.
"""
import argparse
import datetime
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard, rnd  # noqa: E402

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DEFAULT_UNIVERSE = os.path.join(ROOT, "config", "universe.json")
WEIGHTS = {"factor": 0.5, "quality": 0.5}
WINSOR = 3.0
MIN_NAMES = 3  # the composites need >= 3 values per leg


def load_universe(path):
    """-> (ordered {ticker: meta}, gaps). Names in `exclude` are dropped."""
    with open(path, encoding="utf-8") as fh:
        d = json.load(fh)
    excl = {str(t).upper() for t in d.get("exclude") or []}
    uni = {t: (m or {}) for t, m in (d.get("universe") or {}).items() if t.upper() not in excl}
    return uni, []


def held_set(book):
    """yfinance tickers held in a portfolio_context dict (rows[].yahoo, falling back to rows[].ticker)."""
    out = set()
    for r in (book or {}).get("rows") or []:
        t = r.get("yahoo") or r.get("ticker")
        if t:
            out.add(str(t).upper())
    return out


def zscore(values):
    """Plain z across {ticker: value}, winsorised at +/-WINSOR. Non-numeric values are skipped."""
    ok = {t: float(v) for t, v in values.items() if isinstance(v, (int, float)) and not isinstance(v, bool)
          and np.isfinite(v)}
    if len(ok) < MIN_NAMES:
        return {}
    arr = np.array(list(ok.values()))
    sd = float(arr.std())
    if sd == 0:
        return {t: 0.0 for t in ok}
    mu = float(arr.mean())
    return {t: float(np.clip((v - mu) / sd, -WINSOR, WINSOR)) for t, v in ok.items()}


def blend(factor_z, quality_z, weights=None):
    w = weights or WEIGHTS
    return w["factor"] * factor_z + w["quality"] * quality_z


def default_fetch_factors(ticker):
    import quant_factors as qf
    return qf.stock_factors(ticker)


def default_fetch_quality(ticker):
    import quality_tools as qt
    return qt._profit_legs(ticker)


def factor_composites(data):
    """Reuse quant_factors.zscore_vs_peers over a {ticker: stock_factors dict} -> {ticker: composite}."""
    import quant_factors as qf
    names = [t for t, d in data.items() if isinstance(d, dict) and "error" not in d]
    if len(names) < MIN_NAMES:
        return {}
    res = qf.zscore_vs_peers(names[0], names[1:], data={t: data[t] for t in names})
    return {t: z.get("composite") for t, z in (res.get("zscores_vs_peers") or {}).items()}


def quality_composites(legs):
    """Reuse quality_tools.qmj_peers over precomputed legs -> {ticker: quality_composite_z}.
    qmj_peers fetches its own legs, so its leg fetcher is pointed at the dict for the call."""
    import quality_tools as qt
    names = [t for t, d in legs.items() if isinstance(d, dict) and "error" not in d]
    if len(names) < MIN_NAMES:
        return {}
    orig = qt._profit_legs
    qt._profit_legs = lambda t: legs[t]
    try:
        res = qt.qmj_peers(names[0], names[1:])
    finally:
        qt._profit_legs = orig
    return {t: z.get("quality_composite_z") for t, z in (res.get("zscores_vs_peers") or {}).items()}


def build(universe, held=None, top=10, asof=None, fetch_factors=None, fetch_quality=None,
          factor_data=None, quality_data=None, gaps=None):
    """Pure core. universe: {ticker: {region, note?}}. factor_data / quality_data: optional prefetched
    {ticker: dict}; otherwise fetched per name with fetch_factors / fetch_quality (defaults hit the network)."""
    gaps = [] if gaps is None else gaps
    held = {h.upper() for h in (held or set())}
    asof = str(asof or datetime.date.today().isoformat())[:10]
    ff = fetch_factors or default_fetch_factors
    fq = fetch_quality or default_fetch_quality

    fdata, qdata = {}, {}
    for t in universe:
        for store, given, fn, label in ((fdata, factor_data, ff, "factor"), (qdata, quality_data, fq, "quality")):
            if given is not None:
                if t in given:
                    store[t] = given[t]
                continue
            try:
                store[t] = fn(t)
            except Exception as e:
                gaps.append(f"{t}: {label} data failed ({type(e).__name__}: {e})")

    fcomp = factor_composites(fdata)
    qcomp = quality_composites(qdata)
    fz, qz = zscore(fcomp), zscore(qcomp)

    rows = []
    for t, meta in universe.items():
        if t not in fz or t not in qz:
            miss = [n for n, z in (("factor", fz), ("quality", qz)) if t not in z]
            gaps.append(f"{t}: not scored, missing {' and '.join(miss)} composite")
            continue
        rows.append({"ticker": t, "region": meta.get("region"), "factor_z": rnd(fz[t], 3),
                     "quality_z": rnd(qz[t], 3), "screen_score": rnd(blend(fz[t], qz[t]), 3),
                     "held": t.upper() in held})
    rows.sort(key=lambda r: (-r["screen_score"], r["ticker"]))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    queue = [{"ticker": r["ticker"], "region": r["region"], "rank": r["rank"], "status": "queued",
              "screen_score": r["screen_score"],
              "reason": {"factor_z": r["factor_z"], "quality_z": r["quality_z"]}}
             for r in rows if not r["held"]][:max(0, int(top))]
    n_uni = len(universe)
    return {"asof": asof, "universe_size": n_uni, "n_scored": len(rows),
            "coverage": {"scored": len(rows), "universe": n_uni,
                         "pct": rnd(100 * len(rows) / n_uni, 1) if n_uni else None},
            "weights": dict(WEIGHTS), "winsorise_z": WINSOR, "top_n": int(top),
            "composites": {"factor": "quant_factors.zscore_vs_peers composite",
                           "quality": "quality_tools.qmj_peers quality_composite_z"},
            "ranked": rows, "queue": queue, "gaps": gaps,
            "note": "A screen rank is not a recommendation: it queues a name for a committee run "
                    "(Source: screen); the call and the size come from the committee."}


def write_audit(res, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"universe_screen-{res['asof']}.json")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(res, fh, indent=1)
        fh.write("\n")
    return path


def render(res):
    lines = [f"Universe screen {res['asof']}: scored {res['n_scored']}/{res['universe_size']} "
             f"({res['coverage']['pct']}%)", "", "Queue (top not held):"]
    for q in res["queue"]:
        lines.append(f"  #{q['rank']:<3d} {q['ticker']:<10s} {q['region'] or '':<3s} score {q['screen_score']:+.2f}  "
                     f"[{q['status']}]")
    if not res["queue"]:
        lines.append("  (empty)")
    lines.append(f"Gaps: {len(res['gaps'])}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="score the universe and write audits/universe_screen-<asof>.json")
    r.add_argument("--universe", default=DEFAULT_UNIVERSE)
    r.add_argument("--top", type=int, default=10)
    r.add_argument("--book", default=None, help="<run>/portfolio_context.json (marks held names)")
    r.add_argument("--asof", default=None, help="YYYY-MM-DD (default today)")
    r.add_argument("--out-dir", default=os.path.join(ROOT, "audits"))
    r.add_argument("--limit", type=int, default=None, help="score only the first N universe names (quick runs)")
    s = sub.add_parser("show", help="print a saved screen")
    s.add_argument("audit")
    a = ap.parse_args()

    if a.cmd == "show":
        with open(a.audit, encoding="utf-8") as fh:
            print(render(json.load(fh)))
        return
    gaps = []
    uni, g = load_universe(a.universe)
    gaps.extend(g)
    if a.limit:
        uni = dict(list(uni.items())[:a.limit])
    held = set()
    if a.book:
        try:
            with open(a.book, encoding="utf-8") as fh:
                held = held_set(json.load(fh))
        except (OSError, ValueError) as e:
            gaps.append(f"book not read ({type(e).__name__}: {e}); no names marked held")
    res = build(uni, held=held, top=a.top, asof=a.asof, gaps=gaps)
    path = write_audit(res, a.out_dir)
    try:
        path = os.path.relpath(path, ROOT)
    except ValueError:
        pass
    res["audit_file"] = path.replace(os.sep, "/")
    jprint({k: res[k] for k in ("asof", "universe_size", "coverage", "queue", "audit_file")} | {"n_gaps": len(res["gaps"])})


if __name__ == "__main__":
    main_guard(main)
