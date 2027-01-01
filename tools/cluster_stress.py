"""Cluster stress: the AI cluster's share of the BOOK's tail loss, not just of its weight.

The AI-cluster cap in config/taxonomy.json is a WEIGHT cap. Correlations rise in sell-offs, so a 46%
weight can be a much larger share of the book's worst days. This computes it two ways from GBP
daily prices of the current holdings (cash earns 0):

  * tail share (Euler / component expected shortfall): take the book return R_p = sum_i w_i r_i,
    find the worst `alpha` fraction of days; ES_p = mean R_p on those days; holding i contributes
    w_i * mean(r_i | tail day); the contributions sum to ES_p exactly. Cluster share =
    cluster contribution / ES_p.
  * normal-times share (volatility contribution over ALL days): w_i * cov(r_i, R_p) / var(R_p), with
    returns between the days every priced holding has a price (portfolio_opt.common_day_returns).
    The tail share keeps each holding's own returns: after a day its exchange is shut, a two-day move
    is what the book books that day, but in a variance it would overstate that holding.

Both sit next to the cluster's weight (share of NAV and of invested NAV). The gap between them is
the point: a cluster whose tail share is far above its weight is concentrated risk the weight cap
does not see.

Honest limits: a 2-year window with alpha = 5% gives ~25 tail days; that is a sample of a regime,
not a stress test. Fewer than MIN_TAIL_DAYS tail days or MIN_DAYS history -> status "degraded" with
a gap (numbers are still returned). Holdings without price history are listed under `missing` with
their weight, never silently dropped. A missing return is never filled with 0: the window is limited
to the days every priced holding has a return, and a holding that misses days is reported in
`short_history` and `gaps` with its days covered. `window_start`, `window_end` and `tail_days` name
the days the tail share and book loss rest on.

CLI:
  python cluster_stress.py <portfolio_context.json> [--alpha 0.05] [--period 2y] [--cluster ai]

Pure core `cluster_es_share` is offline-testable (tests/test_cluster_stress.py). Network use is in
the CLI path only, through the same GBP-conversion helper as the other book-level jobs
(common.to_base_prices). Advisory: it never changes a limit and never places anything.
"""
import argparse
import json
import math
import os

import numpy as np
import pandas as pd

from common import jprint, main_guard, rnd, row_yahoo, safe, to_base_prices, yf_history
from portfolio_opt import common_day_returns

MIN_TAIL_DAYS = 12   # fewer tail observations than this -> "degraded"
MIN_DAYS = 250       # roughly one trading year of history
TOP_N = 8


def _pct(x):
    return rnd(100.0 * x, 2) if x is not None and np.isfinite(x) else None


def _day(d):
    try:
        return pd.Timestamp(d).strftime("%Y-%m-%d")
    except Exception:
        return str(d)


def own_returns(prices):
    """Each holding's return since its own last price, NaN on a day it has none. Pure."""
    return pd.DataFrame({c: prices[c].dropna().pct_change() for c in prices})


def common_days(returns, weights):
    """Daily returns on the days every priced holding has one. Pure; the one missing-return rule for the
    tail shares here, in holdings_review.py and in perf_stats.py: a day without a return is dropped for the
    whole book, never counted as 0.

    Priced holdings are the columns of `returns` with weight > 0 and at least one return. Returns
    (DataFrame[common day x priced holding], short_history, gaps); short_history lists each priced holding
    that misses days on which another one has a return."""
    cols = [c for c in returns.columns if weights.get(c, 0) > 0 and returns[c].notna().any()]
    if not cols:
        return returns.iloc[0:0, 0:0], [], []
    raw = returns[cols].dropna(how="all")
    df = raw.dropna(how="any")
    short_history, gaps = [], []
    for c in cols:
        covered = int(raw[c].notna().sum())
        if covered == len(raw):
            continue
        rec = {"ticker": c, "weight_pct_nav": _pct(weights[c]),
               "days_covered": covered, "days_missing": len(raw) - covered,
               "first_date": _day(raw[c].first_valid_index()), "last_date": _day(raw[c].last_valid_index())}
        short_history.append(rec)
        gaps.append(f"{c}: {covered} of {len(raw)} days covered ({rec['first_date']} to {rec['last_date']}); "
                    f"{rec['days_missing']} missing day(s) are not counted as zero returns")
    if short_history and len(df):
        gaps.append(f"window limited to the {len(df)} day(s) where all {len(cols)} priced holdings have a "
                    f"return ({_day(df.index[0])} to {_day(df.index[-1])})")
    elif short_history:
        gaps.append(f"no day has a return for all {len(cols)} priced holdings")
    return df, short_history, gaps


def cluster_es_share(prices, weights, members, alpha=0.05, pending=None,
                     min_tail=MIN_TAIL_DAYS, min_days=MIN_DAYS):
    """Cluster share of book expected shortfall and of book variance. Pure.

    prices:  DataFrame[date x holding] of GBP daily prices, NaN on a day a holding has none.
    weights: {holding: weight of NAV} for ALL holdings (cash is the unlisted remainder). Holdings
             without a price history are reported under `missing` (with their weight).
    members: holdings in the cluster. pending: optional extra holdings (reporting only) for
             `es_share_pct_incl_pending`. Returns a dict; every share is in percent."""
    members = set(members)
    pending = set(pending or ())
    df, short_history, day_gaps = common_days(own_returns(prices), weights)
    usable = list(df.columns)
    missing = [{"ticker": t, "weight_pct_nav": _pct(w)} for t, w in weights.items()
               if w > 0 and t not in usable]
    gaps = []
    if missing:
        gaps.append(f"{len(missing)} holding(s) without price history ({sum(m['weight_pct_nav'] for m in missing):.1f}% "
                    f"of NAV) are not in the tail or volatility figures")
    w_all = sum(w for w in weights.values() if w > 0)
    w_cl = sum(weights[t] for t in weights if t in members and weights[t] > 0)
    out = {"alpha": alpha, "weight_pct_nav": _pct(w_cl),
           "weight_pct_invested": _pct(w_cl / w_all) if w_all > 0 else None,
           "missing": missing, "short_history": short_history, "gaps": gaps,
           "window_start": None, "window_end": None, "tail_days": []}
    if not usable:
        gaps.append("no usable return history")
        out.update(status="degraded", n_days=0, n_tail_days=0, vol_share_pct=None, es_share_pct=None,
                   book_es_1d_pct=None, top_contributors=[], es_share_minus_weight_pp=None)
        return out
    gaps.extend(day_gaps)
    n = len(df)
    out["n_days"] = n
    if n:
        out["window_start"], out["window_end"] = _day(df.index[0]), _day(df.index[-1])
    if n < 2:
        gaps.append("no usable return history")
        out.update(status="degraded", n_tail_days=0, vol_share_pct=None, es_share_pct=None,
                   book_es_1d_pct=None, top_contributors=[], es_share_minus_weight_pp=None)
        return out
    w = pd.Series({c: weights[c] for c in usable}, dtype=float)
    rp = df.mul(w, axis=1).sum(axis=1)
    k = max(int(math.ceil(alpha * n)), 1)
    tail = rp.nsmallest(k).index
    es_p = float(rp.loc[tail].mean())
    contrib = w * df.loc[tail].mean()                      # sums to es_p
    in_cl = [c for c in usable if c in members]
    in_pd = [c for c in usable if c in members or c in pending]
    moves = common_day_returns(prices[usable])[0].mul(w, axis=1)
    book_moves = moves.sum(axis=1)
    var_p = float(book_moves.var())
    out["n_tail_days"] = k
    out["tail_days"] = [{"date": _day(d), "book_return_pct": _pct(float(rp.loc[d]))}
                        for d in sorted(tail)]
    out["book_es_1d_pct"] = _pct(es_p)
    out["vol_share_pct"] = _pct(moves[in_cl].sum(axis=1).cov(book_moves) / var_p) if var_p > 0 else None
    if es_p < 0:
        out["es_share_pct"] = _pct(float(contrib[in_cl].sum()) / es_p)
        if pending:
            out["es_share_pct_incl_pending"] = _pct(float(contrib[in_pd].sum()) / es_p)
        top = (contrib / es_p).sort_values(ascending=False).head(TOP_N)
        out["top_contributors"] = [{"ticker": t, "weight_pct": _pct(w[t]), "es_contribution_share_pct": _pct(v)}
                                   for t, v in top.items()]
        out["es_share_minus_weight_pp"] = (rnd(out["es_share_pct"] - out["weight_pct_invested"], 2)
                                           if out["weight_pct_invested"] is not None else None)
    else:
        gaps.append("book expected shortfall is not negative on the worst days: no tail share to report")
        out.update(es_share_pct=None, top_contributors=[], es_share_minus_weight_pp=None)
    if n < min_days:
        gaps.append(f"only {n} days of history (< {min_days})")
    if k < min_tail:
        gaps.append(f"only {k} tail days at alpha={alpha:g} (< {min_tail}): read the share as indicative")
    out["status"] = "degraded" if (n < min_days or k < min_tail or out["es_share_pct"] is None) else "ok"
    return out


def read_sentence(res, label="AI"):
    """One plain sentence for the decision card."""
    w, es, vs = res.get("weight_pct_nav"), res.get("es_share_pct"), res.get("vol_share_pct")
    if es is None or w is None:
        return f"{label} cluster tail share could not be computed ({'; '.join(res.get('gaps') or ['no data'])})."
    pend = res.get("es_share_pct_incl_pending")
    s = (f"{label} cluster is {w:.1f}% of NAV but {es:.0f}% of the book's {res['alpha'] * 100:g}% worst-day "
         f"loss")
    ws, we, nd = res.get("window_start"), res.get("window_end"), res.get("n_days")
    if ws and we:
        dates = [d["date"] for d in (res.get("tail_days") or []) if d.get("date")]
        s += f" over {nd} days ({ws} to {we}"
        if dates:
            s += ("; tail days " + ", ".join(dates) if len(dates) <= 4
                  else f"; {len(dates)} tail days {dates[0]} to {dates[-1]}")
        s += ")"
    if vs is not None:
        s += f" ({vs:.0f}% of normal-times volatility)"
    if pend is not None:
        s += f"; {pend:.0f}% counting pending-classification names"
    return s + "."


def book_prices(book, period="2y"):
    """(daily prices DataFrame in the book's base currency, weights {ticker: w of NAV}, errs)
    from a portfolio_context.json dict. Network: yfinance + FX via common.to_base_prices."""
    nav, base = float(book["nav"]), book.get("base_currency", "GBP")
    errs, prices, weights = [], {}, {}
    for r in book.get("rows") or []:
        tk, gbp = r.get("ticker"), float(r.get("gbp") or 0.0)
        if not tk or gbp <= 0:
            continue
        weights[tk] = weights.get(tk, 0.0) + gbp / nav
        y = row_yahoo(r)
        px = safe(lambda y=y: to_base_prices(yf_history(y, period=period)["Close"], y, base, period=period),
                  tk, errs)
        if px is not None and len(px) > 2:
            prices[tk] = px
    return pd.DataFrame(prices), weights, errs


def book_returns(book, period="2y"):
    """book_prices, with each holding's own returns in place of its prices."""
    prices, weights, errs = book_prices(book, period)
    return own_returns(prices), weights, errs


def main():
    ap = argparse.ArgumentParser(description="Cluster share of book tail loss (Euler expected shortfall)")
    ap.add_argument("book", help="portfolio_context.json")
    ap.add_argument("--alpha", type=float, default=0.05)
    ap.add_argument("--period", default="2y")
    ap.add_argument("--cluster", default="ai")
    a = ap.parse_args()
    with open(a.book, encoding="utf-8") as fh:
        book = json.load(fh)
    rows = book.get("rows") or []
    members = {r["ticker"] for r in rows if r.get("cluster") == a.cluster}
    if a.cluster == "ai":
        members |= set(book.get("ai_cluster_names") or [])
    pending = set(book.get("ai_pending_names") or []) if a.cluster == "ai" else set()
    if not members:
        raise ValueError(f"no holdings in cluster '{a.cluster}' in {os.path.basename(a.book)}")
    prices, weights, errs = book_prices(book, a.period)
    res = cluster_es_share(prices, weights, members, a.alpha, pending=pending)
    res["cluster"] = a.cluster
    res["read"] = read_sentence(res, "AI" if a.cluster == "ai" else a.cluster)
    if errs:
        res["fetch_errors"] = errs
    order = ["status", "cluster", "alpha", "n_days", "window_start", "window_end", "n_tail_days",
             "tail_days", "weight_pct_nav", "weight_pct_invested",
             "vol_share_pct", "es_share_pct", "es_share_minus_weight_pp", "es_share_pct_incl_pending",
             "book_es_1d_pct", "top_contributors", "missing", "short_history", "gaps", "read"]
    out = {k: res[k] for k in order if k in res}
    out.update({k: v for k, v in res.items() if k not in out})
    jprint(out)


if __name__ == "__main__":
    main_guard(main)
