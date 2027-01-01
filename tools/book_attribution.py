"""Book attribution: how the actual portfolio did against a benchmark, and how much of the gap came
from trading versus from the positions already held.

Rebuilds daily holdings by rolling the book's current positions back through broker fills
(trade_stats.load, merged and deduped by trade_id like adherence.py), values them with GBP
total-return prices (common.yf_history + common.to_base_prices) and decomposes the book's return.
Read-only, no broker access. The tracked output carries percentages, percentage points, counts,
dates, tickers, cluster and currency names only: never quantities, prices, NAV or money amounts.

CLI:
  python tools/book_attribution.py --book theses/<run>/portfolio_context.json
         --trades theses/<run>/trade_history.json [--trades other.json ...] [--flows flows.json]
         [--start YYYY-MM-DD ...] [--asof YYYY-MM-DD] [--out-dir audits] [--tolerance-pp 2.0]
         [--decisions decisions] [--log DECISION_LOG.md]
  -> JSON on stdout; with --out-dir also writes <out-dir>/book_attribution-<asof>.json

Windows: ytd, since_peak (book drawdown.peak_date), since_first_decision (earliest logged decision),
custom_<date> per --start. Per window the output holds the book's `actual` return, the `frozen` book
(window-start holdings, never traded) and the scorecard's benchmark set, then, against the primary
benchmark: total_excess = inherited_book (frozen - benchmark) + trading_effect (actual - frozen),
split by cluster, by currency (local return vs FX move) and by ticker.

--flows is a JSON list of {"date": "YYYY-MM-DD", "amount_gbp": <signed, + = deposit>}.
"""
import argparse
import datetime
import json
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import (BOND_CLUSTER, IBKR_YAHOO, fx_rate, jprint, main_guard, quote_currency,  # noqa: E402
                    to_base_prices, yf_history)
from scorecard import PRIMARY, BENCHMARKS  # noqa: E402
import trade_stats  # noqa: E402

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
BASE = "GBP"
QTY_EPS = 1e-6
CASH_FLOOR_PCT = -2.0


def _r(x, nd):
    try:
        if x is None or not np.isfinite(x):
            return None
        return round(float(x), nd)
    except (TypeError, ValueError):
        return None


def _date(s):
    return pd.Timestamp(str(s)[:10]) if len(str(s)) == 10 or "-" in str(s) else pd.Timestamp(
        datetime.datetime.strptime(str(s)[:8], "%Y%m%d"))


def cluster_map(taxonomy):
    """ticker -> cluster, built the way portfolio_context.py builds CLUSTER from config/taxonomy.json."""
    tax = taxonomy or {}
    out = dict((tax.get("clusters") or {}).get("members") or {})
    for tk in (tax.get("bullion") or {}).get("members") or []:
        out.setdefault(tk, "gold")
    ai = tax.get("ai_cluster") or {}
    for tk in ai.get("members") or []:
        out[tk] = ai.get("key", "ai")
    return out


def load_fills(paths):
    """Merged trades from several exports, deduped by trade_id, oldest first."""
    seen, out = set(), []
    for p in paths:
        for t in trade_stats.load(p):
            tid = t.get("trade_id")
            if tid in seen:
                continue
            seen.add(tid)
            out.append(t)
    out.sort(key=lambda t: t.get("trade_time") or "")
    return out


def default_price_fn(earliest):
    """price_fn(yahoo) -> (local close Series, GBP close Series), memoised. Prices are dividend and
    split adjusted (common.yf_history); GBP conversion is common.to_base_prices."""
    import decision_scoring as ds
    period = ds._period_for(earliest - datetime.timedelta(days=15))
    memo = {}

    def get(tk):
        if tk not in memo:
            local = yf_history(tk, period)["Close"].dropna()
            memo[tk] = (local, to_base_prices(local, tk, BASE, period=period))
        return memo[tk]
    return get


def _clean(s, end):
    s = pd.Series(s).astype(float).dropna()
    ix = pd.DatetimeIndex(s.index)
    if ix.tz is not None:
        ix = ix.tz_convert(None)
    s.index = ix.normalize()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s[s.index <= end]


def _at(series, ts):
    """Last value on/before ts, else None."""
    s = series[series.index <= ts]
    return float(s.iloc[-1]) if len(s) else None


EXCH_SUFFIX = {}
for _ex in ("LSE", "LSEETF", "TRWBUK", "TRWBUKETF", "TRQXUK", "BATEUK", "CHIXUK"):
    EXCH_SUFFIX[_ex] = ".L"
for _ex, _sfx in (("SEHK", ".HK"), ("TSEJ", ".T"), ("JPNNEXT", ".T"), ("ASX", ".AX"), ("CHIXAU", ".AX"),
                  ("TSE", ".TO"), ("AEQLIT", ".TO"), ("AEQNEO", ".TO"), ("OMXNO", ".OL"), ("CPH", ".CO"),
                  ("IBIS", ".DE"), ("IBIS2", ".DE"), ("GETTEX", ".DE"), ("GETTEX2", ".DE"), ("TGATE", ".DE"),
                  ("FWB", ".DE"), ("SBF", ".PA"), ("AEB", ".AS"), ("DXEEN", ".AS"), ("BVME", ".MI"),
                  ("BM", ".MC")):
    EXCH_SUFFIX[_ex] = _sfx
LSE_VENUES = frozenset(k for k, v in EXCH_SUFFIX.items() if v == ".L")
CCY_SUFFIX = {"GBP": [".L"], "HKD": [".HK"], "JPY": [".T"], "AUD": [".AX"], "CAD": [".TO"], "NOK": [".OL"],
              "DKK": [".CO"], "SEK": [".ST"], "CHF": [".SW"], "EUR": [".DE", ".PA", ".AS", ".MI"]}
SANITY_BAND = (0.6, 1.6)
REG_MIN_WEEKS = 12
REG_BLOCK = 4


def _sane(ratio):
    lo, hi = SANITY_BAND
    return ratio is not None and (lo <= ratio <= hi or lo <= ratio / 100.0 <= hi)


def _category(msg):
    m = msg.lower()
    if "regression" in m:
        return "regression"
    if "reconstructed ytd differs" in m or "performance_twr" in m or m.startswith("reconciliation") \
            or "drawdown" in m:
        return "reconciliation"
    if "usd-quoted lse" in m or "inferred" in m or "no symbol accepted" in m:
        return "mapping"
    if "unpriced" in m or "no usable price" in m or "excluded" in m or "benchmark price" in m \
            or "before its first price" in m:
        return "unpriced"
    if "--flows" in m or "flows" in m:
        return "flows"
    if "not in the export" in m or "fills dated after" in m or "no stock fills" in m or "clamped" in m:
        return "fills-coverage"
    return "windows"


def factor_regression(y, X, names, block=4, n_boot=2000, seed=0):
    """OLS of y on X with an intercept (np.linalg.lstsq) and a moving-block bootstrap (block length `block`,
    ceil(n/block) block starts drawn uniformly from 0..n-block, truncated to n; rank-deficient draws skipped;
    percentile 2.5/97.5 intervals). y: (n,), X: (n, k). Returns alpha, beta{name}, alpha_ci, beta_ci{name},
    r_squared, resid_sd (ddof = k + 1), n. numpy only."""
    y = np.asarray(y, dtype=float)
    X = np.asarray(X, dtype=float).reshape(len(y), -1)
    n, k = X.shape
    A = np.column_stack([np.ones(n), X])
    coef = np.linalg.lstsq(A, y, rcond=None)[0]
    resid = y - A @ coef
    ssr = float(resid @ resid)
    sst = float(((y - y.mean()) ** 2).sum())
    dof = n - k - 1
    blk = max(1, min(int(block), n))
    nb = int(np.ceil(n / blk))
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n - blk + 1, size=(n_boot, nb))
    draws = []
    for st in starts:
        ix = (st[:, None] + np.arange(blk)[None, :]).ravel()[:n]
        Ab = A[ix]
        if np.linalg.matrix_rank(Ab) < k + 1:
            continue
        draws.append(np.linalg.lstsq(Ab, y[ix], rcond=None)[0])
    if draws:
        d = np.array(draws)
        lo, hi = np.percentile(d, 2.5, axis=0), np.percentile(d, 97.5, axis=0)
        cis = [[float(a), float(b)] for a, b in zip(lo, hi)]
    else:
        cis = [None] * (k + 1)
    return {"alpha": float(coef[0]), "beta": {nm: float(coef[i + 1]) for i, nm in enumerate(names)},
            "alpha_ci": cis[0], "beta_ci": {nm: cis[i + 1] for i, nm in enumerate(names)},
            "r_squared": (1.0 - ssr / sst) if sst > 0 else None,
            "resid_sd": float(np.sqrt(ssr / dof)) if dof > 0 else None, "n": int(n),
            "n_boot_valid": len(draws)}


def build(book, fills, price_fn, asof=None, starts=None, flows=None, first_decision=None,
          tolerance_pp=2.0, taxonomy=None, n_files=0, nd=2, fx_fn=None, with_series=False, growth_proxy="QQQ"):
    """Pure core. book: portfolio_context dict; fills: trade dicts; price_fn(yahoo) -> (local, gbp)
    Series; flows: [{date, amount_gbp}]; fx_fn(ccy, date) -> GBP per unit (default: the book's
    fx_rates_to_gbp). No file or network access."""
    gaps = []
    book = book if isinstance(book, dict) else {}
    book_asof = book.get("as_of")
    asof = asof or book_asof
    if book_asof and str(asof)[:10] != str(book_asof)[:10]:
        raise ValueError(f"asof {asof} differs from the book as_of {book_asof}: pass the portfolio_context "
                         "snapshot for that date")
    asof_ts = _date(asof)
    clusters = cluster_map(taxonomy)
    raw_rows = book.get("rows")
    if not isinstance(raw_rows, list):
        gaps.append("book has no rows list; no positions to attribute")
        raw_rows = []
    rows = {r["ticker"]: r for r in raw_rows if isinstance(r, dict) and r.get("ticker")}
    fx_book = book.get("fx_rates_to_gbp") if isinstance(book.get("fx_rates_to_gbp"), dict) else {}
    twr = book.get("performance_twr")
    if not isinstance(twr, dict):
        gaps.append("book performance_twr has an unexpected shape; reconciliation incomplete")
        twr = {}
    dd = book.get("drawdown")
    if not isinstance(dd, dict):
        gaps.append("book drawdown has an unexpected shape; peak window and peak check skipped")
        dd = {}

    def fx(c, d):
        if not c or c == "GBP":
            return 1.0
        if fx_fn is not None:
            try:
                v = fx_fn(c, d)
                if v is not None and np.isfinite(v) and float(v) > 0:
                    return float(v)
            except Exception:
                pass
        v = fx_book.get(c)
        return float(v) if isinstance(v, (int, float)) and v > 0 else None

    def match_row(sym):
        if sym in rows:
            return sym
        m = [t for t in rows if t.startswith(sym + " ")]
        return m[0] if len(m) == 1 else sym

    # ---- fills -> events (stock and bond only; CASH conversions are ignored)
    events, fills_all = [], []
    for t in fills or []:
        if t.get("sec_type") not in ("STK", "BOND") or t.get("side") not in ("BUY", "SELL") \
                or not t.get("trade_time") or not t.get("size"):
            continue
        d = _date(t["trade_time"][:10])
        fills_all.append(d)
        if d > asof_ts:
            continue
        events.append({"tk": match_row(t["symbol"]), "sym": t["symbol"], "date": d,
                       "dq": float(t["size"]) * (1 if t["side"] == "BUY" else -1),
                       "net": t.get("net_amount"), "price": t.get("price"), "size": float(t["size"]),
                       "ccy": t.get("currency"), "sec": t["sec_type"], "exch": t.get("exchange")})
    events.sort(key=lambda e: e["date"])
    stk_fills = [e for e in events if e["sec"] == "STK"]
    fills_first = min(fills_all).strftime("%Y-%m-%d") if fills_all else None
    fills_last = max(fills_all).strftime("%Y-%m-%d") if fills_all else None
    if book_asof and any(e["date"] > _date(book_asof) for e in events):
        gaps.append(f"fills dated after the book date {book_asof} are in the export; the book positions "
                    "do not include them, so holdings are misstated")

    # ---- instruments
    inst = {}
    for tk, r in rows.items():
        inst[tk] = {"tk": tk, "sym": tk, "row": r, "qty": float(r.get("qty") or 0.0), "gbp": r.get("gbp"),
                    "cluster": r.get("cluster"), "unpriced": None, "yahoo": None, "ccy": r.get("currency"),
                    "evs": []}
    for e in events:
        if e["tk"] not in inst:
            inst[e["tk"]] = {"tk": e["tk"], "sym": e["sym"], "row": None, "qty": 0.0, "gbp": None,
                             "cluster": None, "unpriced": None, "yahoo": None, "ccy": None, "evs": []}
        inst[e["tk"]]["evs"].append(e)

    pxmemo = {}

    def get_px(y):
        if y not in pxmemo:
            try:
                res = price_fn(y)
                if res is None:
                    raise ValueError("no price series")
                loc, gbp = _clean(res[0], asof_ts), _clean(res[1], asof_ts)
                pxmemo[y] = (loc, gbp) if not (loc.empty or gbp.empty) else None
            except Exception:
                pxmemo[y] = None
        return pxmemo[y]

    mapping = []

    def resolve(it):
        tk, sym, row, evs = it["tk"], it["sym"], it["row"], it["evs"]
        counts = {}
        for e in evs:
            if e["ccy"]:
                counts[e["ccy"]] = counts.get(e["ccy"], 0) + 1
        ccy = max(counts, key=counts.get) if counts else (row or {}).get("currency")
        it["ccy"] = ccy
        if any(e["sec"] == "BOND" for e in evs) or " " in tk:
            it["unpriced"] = "bond or description-style line"
            return
        ry = (row or {}).get("yahoo")
        trusted = ry if ry and ry != tk else IBKR_YAHOO.get(sym)
        if trusted:
            it["yahoo"], it["ccy"] = trusted, quote_currency(trusted)
            return
        if ccy is None or (quote_currency(sym) == ccy and get_px(sym) is not None):
            it["yahoo"], it["ccy"] = sym, quote_currency(sym)
            return
        exch = {}
        for e in evs:
            if e["exch"]:
                exch[e["exch"]] = exch.get(e["exch"], 0) + 1
        cands = []
        for ex in sorted(exch, key=lambda k: -exch[k]):
            if ex in EXCH_SUFFIX and (EXCH_SUFFIX[ex], "exchange") not in cands:
                cands.append((EXCH_SUFFIX[ex], "exchange"))
        for sfx in CCY_SUFFIX.get(ccy, []):
            if sfx not in [c[0] for c in cands]:
                cands.append((sfx, "currency"))
        ref = None
        pe = [e for e in evs if e["price"]]
        if pe:
            ref = (pe[-1]["date"], float(pe[-1]["price"]))
        elif row and row.get("price_local") and book_asof:
            ref = (_date(book_asof), float(row["price_local"]))
        base = sym.rstrip(".")
        lse_seen = any(ex in LSE_VENUES for ex in exch)
        for sfx, basis in cands:
            b = base.zfill(4) if sfx == ".HK" and base.isdigit() else base
            y = b + sfx
            px = get_px(y)
            if px is None:
                continue
            if ref is not None:
                close = _at(px[0], ref[0])
                if close is None or ref[1] <= 0 or not _sane(close / ref[1]):
                    continue
            qc = quote_currency(y)
            usd_lse = ccy == "USD" and sfx == ".L" and lse_seen
            if qc != ccy and not usd_lse:
                continue
            if usd_lse and qc != ccy:
                gaps.append(f"{tk}: USD-quoted LSE line priced without FX conversion ({y})")
            it["yahoo"], it["ccy"] = y, qc
            mapping.append({"ticker": tk, "yahoo": y, "basis": basis})
            return
        it["unpriced"] = f"no symbol accepted for {sym} ({ccy})"
        gaps.append(f"{tk}: no symbol accepted for {sym} ({ccy}); unpriced")

    raw = {}
    for tk, it in inst.items():
        resolve(it)
        if it["unpriced"]:
            continue
        px = get_px(it["yahoo"])
        if px is None:
            it["unpriced"] = "no usable price series"
        else:
            raw[tk] = px
    for tk, it in inst.items():
        if not it["ccy"]:
            it["ccy"] = quote_currency(it["yahoo"]) if it["yahoo"] else None
        if not it["cluster"]:
            held = clusters.get(tk) or clusters.get(it["sym"]) or clusters.get(it["yahoo"])
            bond = any(e["sec"] == "BOND" for e in it["evs"])
            it["cluster"] = held or (BOND_CLUSTER if bond else "unclassified")

    bench_px, bench_err, bench_loc = {}, set(), {}
    for comps in BENCHMARKS.values():
        for btk in comps:
            if btk in bench_px or btk in bench_err:
                continue
            try:
                res = price_fn(btk)
                bench_px[btk] = _clean(res[1], asof_ts)
                bench_loc[btk] = _clean(res[0], asof_ts)
            except Exception:
                bench_err.add(btk)
                gaps.append(f"benchmark price series unavailable for {btk}")

    reg_err, growth_px = None, None
    try:
        growth_px = _clean(price_fn(growth_proxy)[1], asof_ts)
        if growth_px.empty:
            raise ValueError("empty")
    except Exception:
        reg_err = f"growth proxy {growth_proxy} unavailable"
    if reg_err is None and PRIMARY not in bench_px:
        reg_err = f"market proxy {PRIMARY} unavailable"
    if reg_err is None and not ("SPY" in bench_px and "SPY" in bench_loc):
        reg_err = "USD proxy SPY unavailable"
    if reg_err:
        gaps.append(f"regression skipped for all windows: {reg_err}")

    dates = set()
    for loc, gbp in raw.values():
        dates |= set(gbp.index)
    for s in bench_px.values():
        dates |= set(s.index)
    idx = pd.DatetimeIndex(sorted(dates))
    T = len(idx)
    if T < 2:
        gaps.append("fewer than two price days available up to asof; nothing to attribute")
        return _empty(asof, fills_first, fills_last, len(stk_fills), n_files, flows, book_asof, gaps, nd, mapping)

    names = [tk for tk in inst if (inst[tk]["qty"] > 0 or inst[tk]["evs"])]
    N = len(names)
    first_valid, Lm, Gm = {}, np.full((T, N), np.nan), np.full((T, N), np.nan)
    for j, tk in enumerate(names):
        if tk in raw and not inst[tk]["unpriced"]:
            loc, gbp = raw[tk]
            Lm[:, j] = loc.reindex(idx.union(loc.index)).ffill().reindex(idx).to_numpy()
            Gm[:, j] = gbp.reindex(idx.union(gbp.index)).ffill().reindex(idx).to_numpy()
            if not np.isfinite(Gm[:, j]).any():
                inst[tk]["unpriced"] = "no price on the attribution calendar"
            else:
                first_valid[tk] = int(np.argmax(np.isfinite(Gm[:, j])))

    def pos(ts):
        return min(int(idx.searchsorted(ts, side="left")), T - 1)

    fac = None
    if reg_err is None:
        def onto(sr):
            return sr.reindex(idx.union(sr.index)).ffill().reindex(idx).to_numpy()
        with np.errstate(divide="ignore", invalid="ignore"):
            fm, fg = onto(bench_px[PRIMARY]), onto(growth_px)
            fu = onto(bench_px["SPY"]) / onto(bench_loc["SPY"])      # USD in GBP: GBP close / local close
        fac = {"market": fm, "growth": fg, "usd": fu}

    # ---- anchor each priced instrument's GBP price level; unpriced lines are valued at 1.0 per GBP of value
    P = np.zeros((T, N))
    Lret, Tret = np.zeros((T, N)), np.zeros((T, N))
    for j, tk in enumerate(names):
        it = inst[tk]
        ev = it["evs"]
        held = it["qty"] > QTY_EPS and it["gbp"] is not None and float(it["gbp"]) > 0
        if not it["unpriced"]:
            g = Gm[:, j].copy()
            g[:first_valid[tk]] = g[first_valid[tk]]          # valuation only; flagged below if held
            l_ = Lm[:, j].copy()
            l_[:first_valid[tk]] = l_[first_valid[tk]]
            scale = None
            if held:
                scale = float(it["gbp"]) / (it["qty"] * g[-1])
            elif ev:
                e = ev[-1]
                per = abs(e["net"]) / e["size"] if e["net"] is not None else e["price"]
                k = pos(e["date"])
                if per and np.isfinite(g[k]) and g[k] > 0:
                    if not e["ccy"] or e["ccy"] == quote_currency(it["yahoo"]):
                        if l_[k] > 0:
                            scale = float(per) / l_[k]
                    else:                                       # trusted proxy: fill currency differs
                        rate = fx(e["ccy"], e["date"])
                        if rate:
                            scale = float(per) * rate / g[k]
            if scale is None or not np.isfinite(scale) or scale <= 0:
                it["unpriced"] = "no anchor for the price level"
            else:
                P[:, j] = scale * g
                with np.errstate(divide="ignore", invalid="ignore"):
                    Tret[1:, j] = P[1:, j] / P[:-1, j] - 1.0
                    Lret[1:, j] = l_[1:] / l_[:-1] - 1.0
                Tret[~np.isfinite(Tret)] = 0.0
                Lret[~np.isfinite(Lret)] = 0.0
        if it["unpriced"]:
            P[:, j] = 1.0

    def event_gbp(e):
        if e["net"] is not None:
            base = abs(float(e["net"]))
        elif e["price"] is not None:
            base = float(e["price"]) * e["size"] / (100.0 if e["sec"] == "BOND" else 1.0)
        else:
            return None
        rate = fx(e["ccy"], e["date"])
        return base * rate if rate else None

    dropped = set()
    ev_amt = {}
    for tk in names:
        if inst[tk]["unpriced"]:
            for e in inst[tk]["evs"]:
                a = event_gbp(e)
                if a is None:
                    gaps.append(f"{tk}: unpriced and no GBP rate or amount for a fill ({e['ccy']}); "
                                "instrument excluded")
                    dropped.add(tk)
                    break
                ev_amt[id(e)] = a

    # ---- roll holdings (unpriced lines: GBP value) and cash back from the book
    D = np.zeros((T, N))
    col = {tk: j for j, tk in enumerate(names)}
    for e in events:
        if e["tk"] in dropped:
            continue
        sign = 1.0 if e["dq"] > 0 else -1.0
        D[pos(e["date"]), col[e["tk"]]] += sign * ev_amt[id(e)] if id(e) in ev_amt else e["dq"]
    F = np.zeros(T)
    for fl in flows or []:
        d = _date(fl["date"])
        if d <= asof_ts:
            F[pos(d)] += float(fl["amount_gbp"])
    Q = np.zeros((T, N))
    for tk in names:
        it = inst[tk]
        if tk in dropped:
            continue
        if it["unpriced"]:
            Q[T - 1, col[tk]] = float(it["gbp"]) if it["qty"] > QTY_EPS and it["gbp"] else 0.0
        else:
            Q[T - 1, col[tk]] = it["qty"]
    C = np.zeros(T)
    C[T - 1] = float(book.get("cash") or 0.0)
    if book.get("cash") is None:
        gaps.append("book has no cash value; cash is taken as zero")
    clamped = set()
    for t in range(T - 1, 0, -1):
        C[t - 1] = C[t] + float((D[t] * P[t]).sum()) - F[t]
        q = Q[t] - D[t]
        for j, tk in enumerate(names):
            if q[j] < -QTY_EPS:
                clamped.add(tk)
            if q[j] < 0:
                q[j] = 0.0
        Q[t - 1] = q
    for tk in sorted(clamped):
        gaps.append(f"{tk}: rolled-back quantity went negative and was clamped to zero "
                    "(missing fills, a split or a transfer)")
    for j, tk in enumerate(names):
        if tk in first_valid and first_valid[tk] > 0 and (Q[:first_valid[tk], j] > QTY_EPS).any():
            gaps.append(f"{tk}: held on days before its first price ({idx[first_valid[tk]].strftime('%Y-%m-%d')}); "
                        "those days earn zero")

    V = (Q * P).sum(axis=1) + C
    pnl = np.zeros((T, N))
    pnl[1:] = Q[:-1] * (P[1:] - P[:-1])
    Vprev = V[:-1]
    rr = np.zeros(T)
    bad_v = Vprev <= 1e-9
    if bad_v.any():
        gaps.append("reconstructed portfolio value was not positive on some days; those days are skipped "
                    "(external flows likely: pass --flows)")
    with np.errstate(divide="ignore", invalid="ignore"):
        rr[1:] = np.where(bad_v, 0.0, pnl[1:].sum(axis=1) / np.where(bad_v, 1.0, Vprev))
    wt = np.where(V[:, None] > 1e-9, Q * P / np.where(V > 1e-9, V, 1.0)[:, None], 0.0)
    cw = np.where(V > 1e-9, C / np.where(V > 1e-9, V, 1.0), 0.0)

    for tk in names:
        if inst[tk]["unpriced"] and tk not in dropped:
            gaps.append(f"{tk}: unpriced ({inst[tk]['unpriced']}); tracked by GBP value at zero return, "
                        f"average weight {_r(wt[:, col[tk]].mean() * 100, nd)}%")

    def actual_ret(i0, iN):
        return float(np.prod(1.0 + rr[i0 + 1:iN + 1]) - 1.0)

    def bench_ret(d0, d1):
        out = {}
        for name, comps in BENCHMARKS.items():
            tot, ok = 0.0, True
            for btk, w in comps.items():
                s = bench_px.get(btk)
                a = _at(s, d0) if s is not None else None
                b = _at(s, d1) if s is not None else None
                if a is None or b is None or a <= 0:
                    ok = False
                    break
                tot += w * (b / a - 1.0)
            out[name] = tot if ok else None
        return out

    def reg_block(name, i0):
        if fac is None:
            return None
        if not all(np.isfinite(v[i0]) for v in fac.values()):
            gaps.append(f"{name}: regression skipped: a factor has no price at the window base")
            return None
        wk = {}
        for t in range(i0 + 1, T):
            iso = idx[t].isocalendar()
            wk.setdefault((int(iso[0]), int(iso[1])), []).append(t)
        with np.errstate(divide="ignore", invalid="ignore"):
            dr = {kk: v[1:] / v[:-1] - 1.0 for kk, v in fac.items()}     # dr[j] is the return on day j + 1
        yw, mw, gw, uw = [], [], [], []
        for _, days in sorted(wk.items()):
            yw.append(float(np.prod([1.0 + rr[t] for t in days]) - 1.0))
            comp = {kk: float(np.prod([1.0 + dr[kk][t - 1] for t in days]) - 1.0) for kk in dr}
            mw.append(comp["market"])
            gw.append(comp["growth"] - comp["market"])
            uw.append(comp["usd"])
        n = len(yw)
        if n < REG_MIN_WEEKS:
            gaps.append(f"{name}: regression skipped: {n} weekly observations (need {REG_MIN_WEEKS})")
            return None
        y, m, g, u = map(np.asarray, (yw, mw, gw, uw))
        fr = factor_regression(y, np.column_stack([m, g, u]), ["market", "growth_tilt", "usd"], block=REG_BLOCK)
        b = fr["beta"]
        parts = [(b["market"] - 1.0) * m.sum(), b["growth_tilt"] * g.sum(), b["usd"] * u.sum(), fr["alpha"] * n]
        parts = [_r(x * 100, nd) for x in parts]

        def ci(c, scale=1.0):
            return [_r(c[0] * scale, nd), _r(c[1] * scale, nd)] if c else None
        ac = fr["alpha_ci"]
        spans = True if ac is None else bool(ac[0] <= 0.0 <= ac[1])
        ann = fr["alpha"] * 52 * 100
        if spans:
            reading = ("After market, growth-tilt and USD exposure, the remaining weekly return is not "
                       "distinguishable from zero over this window.")
        else:
            lo, hi = sorted((abs(ac[0]) * 5200, abs(ac[1]) * 5200))
            reading = (f"After market, growth-tilt and USD exposure, the book {'gained' if ann > 0 else 'lost'} "
                       f"about {abs(ann):.0f}% a year (95% interval {lo:.0f}% to {hi:.0f}%) that the three "
                       f"exposures do not explain; rerun with another --growth-proxy before relying on it.")
        out = {"frequency": "weekly", "n_weeks": n, "block_weeks": REG_BLOCK,
               "proxies": {"market": PRIMARY, "growth_tilt": f"{growth_proxy} minus {PRIMARY}",
                           "usd": "USD in GBP (from SPY GBP/local)"},
               "beta": {nm: {"value": _r(b[nm], nd), "ci95": ci(fr["beta_ci"][nm])} for nm in b},
               "alpha_pct_per_week": {"value": _r(fr["alpha"] * 100, nd), "ci95": ci(ac, 100.0)},
               "alpha_pct_annualised": {"value": _r(ann, nd), "ci95": ci(ac, 5200.0)},
               "r_squared": _r(fr["r_squared"], nd),
               "residual_vol_pct_annualised": _r(fr["resid_sd"] * np.sqrt(52) * 100, nd)
               if fr["resid_sd"] is not None else None,
               "excess_decomposition_pp": {"market_beta_gap": parts[0], "growth_tilt": parts[1], "usd": parts[2],
                                           "alpha": parts[3], "total": _r(sum(parts), nd)},
               "alpha_spans_zero": spans, "reading": reading}
        if n < 26:
            out["note"] = "fewer than 26 weeks: indicative only"
        return out

    def window(name, i0):
        iN = T - 1
        r = slice(i0 + 1, iN + 1)
        actual = actual_ret(i0, iN)
        vp = V[i0:iN]
        vp_safe = np.where(vp > 1e-9, vp, np.nan)
        with np.errstate(invalid="ignore", divide="ignore"):
            craw = np.nansum(pnl[r] / vp_safe[:, None], axis=0)
            val_prev = Q[i0:iN] * P[i0:iN]
            lp = np.nansum(val_prev * Lret[r] / vp_safe[:, None], axis=0)
            fp = np.nansum(val_prev * (Tret[r] - Lret[r]) / vp_safe[:, None], axis=0)
        k = actual / craw.sum() if abs(craw.sum()) >= 1e-12 else 1.0
        c, lp, fp = craw * k, lp * k, fp * k
        Q0 = Q[i0]
        vf0 = float(Q0 @ P[i0] + C[i0])
        vfe = float(Q0 @ P[iN] + C[i0])
        frozen = vfe / vf0 - 1.0 if vf0 > 1e-9 else float("nan")
        cf = Q0 * (P[iN] - P[i0]) / vf0 if vf0 > 1e-9 else np.zeros(N)
        d0, d1 = idx[i0], idx[iN]
        bm = bench_ret(d0, d1)
        a_p, f_p = _r(actual * 100, nd), _r(frozen * 100, nd)
        b_p = {k_: _r(v * 100, nd) if v is not None else None for k_, v in bm.items()}
        prim = b_p.get(PRIMARY)
        if prim is None:
            gaps.append(f"{name}: primary benchmark {PRIMARY} unavailable; decomposition not computed")
            dec = {"vs": PRIMARY, "total_excess": None, "inherited_book": None, "trading_effect": None}
        else:
            dec = {"vs": PRIMARY, "total_excess": _r(a_p - prim, nd), "inherited_book": _r(f_p - prim, nd),
                   "trading_effect": _r(a_p - f_p, nd)}
        # by cluster
        cl = {}
        for j, tk in enumerate(names):
            g = cl.setdefault(inst[tk]["cluster"], [0.0, 0.0, 0.0])
            g[0] += c[j]
            g[1] += cf[j]
            g[2] += wt[i0:iN, j].mean() * 100
        cl["cash"] = [0.0, 0.0, float(cw[i0:iN].mean() * 100)]
        by_cluster = sorted(({"cluster": n, "actual": _r(v[0] * 100, nd), "frozen": _r(v[1] * 100, nd),
                              "trading_effect": _r((v[0] - v[1]) * 100, nd), "avg_weight_pct": _r(v[2], nd)}
                             for n, v in cl.items()), key=lambda x: -(x["avg_weight_pct"] or 0))
        cu = {}
        for j, tk in enumerate(names):
            g = cu.setdefault(inst[tk]["ccy"] or "unknown", [0.0, 0.0, 0.0])
            g[0] += lp[j]
            g[1] += fp[j]
            g[2] += wt[i0:iN, j].mean() * 100
        by_ccy = sorted(({"currency": n, "local": _r(v[0] * 100, nd), "fx": _r(v[1] * 100, nd),
                          "total": _r((v[0] + v[1]) * 100, nd), "avg_weight_pct": _r(v[2], nd)}
                         for n, v in cu.items()), key=lambda x: -(x["avg_weight_pct"] or 0))
        te = sorted(((tk, (c[j] - cf[j]) * 100) for j, tk in enumerate(names)), key=lambda x: x[1])
        worst = [{"ticker": tk, "pp": _r(v, nd)} for tk, v in te if v < 0][:5]
        best = [{"ticker": tk, "pp": _r(v, nd)} for tk, v in reversed(te) if v > 0][:5]
        out = {"start": d0.strftime("%Y-%m-%d"), "end": d1.strftime("%Y-%m-%d"), "days": int(iN - i0),
                "returns_pct": {"actual": a_p, "frozen": f_p, "benchmarks": b_p},
                "decomposition_pp": dec, "by_cluster_pp": by_cluster, "by_currency_pp": by_ccy,
                "by_ticker_trading_effect_pp": {"worst": worst, "best": best},
                "cash": {"avg_weight_pct": _r(cw[i0:iN].mean() * 100, nd),
                         "min_weight_pct": _r(cw[i0:iN].min() * 100, nd)}}
        blk = reg_block(name, i0)
        if blk:
            out["factor_regression"] = blk
        return out

    def base_on_or_before(ts):
        k = int(idx.searchsorted(ts, side="right")) - 1
        return k if k >= 0 else None

    def base_before(ts):
        k = int(idx.searchsorted(ts, side="left")) - 1
        return k if k >= 0 else None

    def period_base(label, first_day):
        k = base_before(first_day)
        if k is None:
            k = int(idx.searchsorted(first_day, side="left"))
            if k < T:
                gaps.append(f"{label}: no price before {first_day.strftime('%Y-%m-%d')}; the base is the first "
                            f"available day {idx[k].strftime('%Y-%m-%d')}")
        return k

    wins = {}
    ystart = pd.Timestamp(year=asof_ts.year, month=1, day=1)
    specs = [("ytd", ("period", "ytd", ystart))]
    pk = dd.get("peak_date")
    if pk:
        try:
            specs.append(("since_peak", ("on", _date(pk))))
        except Exception:
            gaps.append("since_peak: peak_date not parseable")
    else:
        gaps.append("since_peak: book has no drawdown.peak_date")
    if first_decision:
        specs.append(("since_first_decision", ("on", _date(first_decision))))
    else:
        gaps.append("since_first_decision: no decision date available")
    for s in starts or []:
        specs.append((f"custom_{str(s)[:10]}", ("on", _date(s))))
    for name, spec in specs:
        if spec[0] == "period":
            i0 = period_base(name, spec[2])
        else:
            ts = spec[1]
            if ts < idx[0]:
                gaps.append(f"{name}: start {ts.strftime('%Y-%m-%d')} is before the first available price "
                            f"{idx[0].strftime('%Y-%m-%d')}; window skipped")
                continue
            i0 = base_on_or_before(ts)
        if i0 is None or i0 >= T - 1:
            gaps.append(f"{name}: start is not before asof; window skipped")
            continue
        wins[name] = window(name, i0)

    # ---- reconciliation
    rec = {"tolerance_pp": tolerance_pp}
    k_ytd = None
    for label, first in (("ytd", ystart), ("mtd", pd.Timestamp(year=asof_ts.year, month=asof_ts.month, day=1))):
        k = period_base(f"reconciliation {label}", first)
        recon = actual_ret(k, T - 1) * 100 if k < T - 1 else None
        if label == "ytd":
            k_ytd = k
        rep = twr.get(label.upper())
        rep = rep * 100 if isinstance(rep, (int, float)) else None
        if rep is None:
            gaps.append(f"book performance_twr has no {label.upper()}; reconciliation incomplete")
        rec[label] = {"reconstructed_pct": _r(recon, nd), "reported_pct": _r(rep, nd),
                      "residual_pp": _r(recon - rep, nd) if recon is not None and rep is not None else None}
    res = rec["ytd"]["residual_pp"]
    rec["within_tolerance"] = bool(abs(res) <= tolerance_pp) if res is not None else None
    if res is not None and not rec["within_tolerance"]:
        gaps.append(f"reconstructed YTD differs from the reported TWR by {res} pp, beyond the "
                    f"{tolerance_pp} pp tolerance (commissions, spreads, dividends, flows or missing fills)")
    if pk and dd.get("peak_nav"):
        try:
            k = base_on_or_before(_date(pk))
            rec["peak_nav_check_pct"] = _r((V[k] / float(dd["peak_nav"]) - 1.0) * 100, nd) if k is not None else None
        except Exception:
            rec["peak_nav_check_pct"] = None
    else:
        rec["peak_nav_check_pct"] = None
    rec["fills_last"] = fills_last
    rec["book_as_of"] = book_asof
    if fills_last and book_asof and (_date(book_asof) - _date(fills_last)).days > 3:
        gaps.append(f"trades after {fills_last} are not in the export; holdings before that date may be misstated")
    if not fills_all:
        gaps.append("no stock fills supplied; actual and frozen coincide")
    rec["cash_weight_pct"] = {"min": _r(cw.min() * 100, nd), "avg": _r(cw.mean() * 100, nd)}
    if (cw * 100 < CASH_FLOOR_PCT).any():
        gaps.append("reconstructed cash weight fell below -2% on some days: external flows likely: deposits, "
                    "withdrawals and dividends are not in the fills; pass --flows")

    # ---- data-quality headline
    priced = np.array([not inst[tk]["unpriced"] and tk not in dropped for tk in names], dtype=bool)
    inv = (Q * P)
    lo = min(k_ytd, T - 1) if k_ytd is not None else 0
    tot = inv[lo:T - 1].sum(axis=1)
    share = np.where(tot > 1e-9, inv[lo:T - 1][:, priced].sum(axis=1) / np.where(tot > 1e-9, tot, 1.0), np.nan)
    share = share[np.isfinite(share)]
    coverage = {"priced_weight_pct": _r(share.mean() * 100, nd) if len(share) else None,
                "n_instruments": int(len(names) - len(dropped)),
                "n_unpriced": int(sum(1 for tk in names if inst[tk]["unpriced"] and tk not in dropped)),
                "n_inferred": len(mapping)}
    gaps = list(dict.fromkeys(gaps))
    degraded = bool(gaps) or rec["within_tolerance"] is not True
    reasons = sorted({_category(g) for g in gaps} | ({"reconciliation"} if rec["within_tolerance"] is not True
                                                     else set()))
    result = {
        "asof": asof, "base_currency": BASE, "primary_benchmark": PRIMARY,
        "inputs": {"book_as_of": book_asof, "fills_first": fills_first, "fills_last": fills_last,
                   "n_stock_fills": len(stk_fills), "n_files": n_files, "flows_supplied": bool(flows)},
        "windows": wins, "reconciliation": rec, "coverage": coverage, "mapping": mapping,
        "status": "degraded" if degraded else "ok", "status_reason": reasons if degraded else [],
        "gaps": gaps, "read_me": READ_ME,
    }
    if with_series:
        result["series"] = {"dates": [d.strftime("%Y-%m-%d") for d in idx],
                            "actual_daily_ret": [float(x) for x in rr]}
    return result


READ_ME = [
    "Holdings are rebuilt by rolling the book's positions back through the fills and priced with GBP "
    "total-return closes (dividends treated as reinvested gross); price levels are anchored to the book "
    "values, so only the return shape comes from Yahoo.",
    "Trades are assumed to execute at the day's close, so commissions, spreads and intraday timing are "
    "outside the trading effect and sit in the reconciliation residual.",
    "Foreign cash balances are not revalued, cash earns nothing, and deposits, withdrawals and dividends are "
    "not in the fills (pass --flows for deposits and withdrawals).",
    "Unpriced lines (bonds, currency-mismatched symbols, no price series) are held at a constant GBP price "
    "and earn zero; each is listed in gaps with its average weight.",
    "Inherited book is the result of holding the window-start positions untouched; trading effect is "
    "everything the trades changed (actual minus frozen). Decomposition is against the primary benchmark.",
    "Benchmarks are fixed-weight sums of each component's GBP total return over the window, with no "
    "rebalancing. The YTD base is the last close of the prior year.",
    "The factor regression is weekly because the book's lines close at different times (non-synchronous "
    "prices bias daily betas against a London-listed benchmark); it has few observations, so the "
    "block-bootstrap intervals are wide.",
    "The usd beta measures USD exposure beyond what VWRP.L in GBP already carries, and the regression's "
    "excess decomposition is an arithmetic sum of weekly returns, so it differs slightly from the compounded "
    "decomposition_pp.",
    "Output carries percentages, percentage points, counts, dates and names only: no quantities, prices or "
    "money amounts.",
]


def _empty(asof, ff, fl, n_stk, n_files, flows, book_asof, gaps, nd, mapping=None):
    return {"asof": asof, "base_currency": BASE, "primary_benchmark": PRIMARY,
            "inputs": {"book_as_of": book_asof, "fills_first": ff, "fills_last": fl, "n_stock_fills": n_stk,
                       "n_files": n_files, "flows_supplied": bool(flows)},
            "windows": {}, "reconciliation": {"within_tolerance": None, "fills_last": fl,
                                               "book_as_of": book_asof},
            "coverage": {"priced_weight_pct": None, "n_instruments": 0, "n_unpriced": 0, "n_inferred": 0},
            "mapping": mapping or [], "status": "degraded",
            "status_reason": sorted({_category(g) for g in gaps}) or ["windows"],
            "gaps": list(dict.fromkeys(gaps)), "read_me": READ_ME}


def _first_decision(log, ddir, gaps):
    try:
        import adherence
        dates = [e.get("date") for e in adherence.load_entries(log, ddir) if e.get("date")]
        return min(dates) if dates else None
    except Exception as ex:
        gaps.append(f"since_first_decision skipped: decision loader failed ({type(ex).__name__})")
        return None


def default_fx_fn():
    """fx_fn(ccy, date) -> GBP per unit via common.fx_rate (memoised); None on failure (build falls
    back to the book's fx_rates_to_gbp)."""
    memo = {}

    def get(ccy, d):
        key = (ccy, pd.Timestamp(d).strftime("%Y-%m-%d"))
        if key not in memo:
            memo[key] = fx_rate(ccy, BASE, asof=key[1], errs=[])
        return memo[key]
    return get


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--book", required=True)
    ap.add_argument("--trades", action="append", default=[])
    ap.add_argument("--flows")
    ap.add_argument("--start", action="append", default=[])
    ap.add_argument("--asof")
    ap.add_argument("--out-dir")
    ap.add_argument("--growth-proxy", default="QQQ")
    ap.add_argument("--tolerance-pp", type=float, default=2.0)
    ap.add_argument("--decisions")
    ap.add_argument("--log")
    a = ap.parse_args()
    with open(a.book, encoding="utf-8") as fh:
        book = json.load(fh)
    fills = load_fills(a.trades)
    flows = None
    if a.flows:
        with open(a.flows, encoding="utf-8") as fh:
            flows = json.load(fh)
    tax = None
    tp = os.path.join(ROOT, "config", "taxonomy.json")
    if os.path.isfile(tp):
        with open(tp, encoding="utf-8") as fh:
            tax = json.load(fh)
    pre_gaps = []
    fd = None
    if a.decisions or a.log:
        fd = _first_decision(a.log, a.decisions, pre_gaps)
    asof = a.asof or book.get("as_of")
    cands = [pd.Timestamp(year=_date(asof).year, month=1, day=1) - pd.Timedelta(days=10)]
    dd0 = book.get("drawdown") if isinstance(book.get("drawdown"), dict) else {}
    for s in list(a.start) + [fd, dd0.get("peak_date")]:
        if s:
            try:
                cands.append(_date(s) - pd.Timedelta(days=10))
            except Exception:
                pass
    for t in fills:
        if t.get("trade_time"):
            cands.append(_date(t["trade_time"][:10]) - pd.Timedelta(days=10))
    earliest = min(cands).date()
    res = build(book, fills, default_price_fn(earliest), asof=a.asof, starts=a.start, flows=flows,
                first_decision=fd, tolerance_pp=a.tolerance_pp, taxonomy=tax, n_files=len(a.trades),
                fx_fn=default_fx_fn(), growth_proxy=a.growth_proxy)
    res["gaps"] = list(dict.fromkeys(pre_gaps + res["gaps"]))
    if pre_gaps:
        res["status"] = "degraded"
        res["status_reason"] = sorted(set(res.get("status_reason") or []) | {"windows"})
    if a.out_dir:
        os.makedirs(a.out_dir, exist_ok=True)
        path = os.path.join(a.out_dir, f"book_attribution-{res['asof']}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(res, fh, indent=2)
        res["wrote"] = [path]
    jprint(res)


if __name__ == "__main__":
    main_guard(main)
