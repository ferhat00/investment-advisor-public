"""Cluster stress: the AI cluster's share of the BOOK's tail loss, not just of its weight.

The AI-cluster cap in config/taxonomy.json is a WEIGHT cap. Correlations rise in sell-offs, so a 46%
weight can be a much larger share of the book's worst days. This computes it two ways from GBP
daily returns of the current holdings (cash earns 0):

  * tail share (Euler / component expected shortfall): take the book return R_p = sum_i w_i r_i,
    find the worst `alpha` fraction of days; ES_p = mean R_p on those days; holding i contributes
    w_i * mean(r_i | tail day); the contributions sum to ES_p exactly. Cluster share =
    cluster contribution / ES_p.
  * normal-times share (volatility contribution over ALL days): w_i * cov(r_i, R_p) / var(R_p).

Both sit next to the cluster's weight (share of NAV and of invested NAV). The gap between them is
the point: a cluster whose tail share is far above its weight is concentrated risk the weight cap
does not see.

Honest limits: a 2-year window with alpha = 5% gives ~25 tail days; that is a sample of a regime,
not a stress test. Fewer than MIN_TAIL_DAYS tail days or MIN_DAYS history -> status "degraded" with
a gap (numbers are still returned). Holdings without price history are listed under `missing` with
their weight, never silently dropped. Days a venue was shut count as a 0 return for that holding.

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

MIN_TAIL_DAYS = 12   # fewer tail observations than this -> "degraded"
MIN_DAYS = 250       # roughly one trading year of history
TOP_N = 8


def _pct(x):
    return rnd(100.0 * x, 2) if x is not None and np.isfinite(x) else None


def cluster_es_share(returns, weights, members, alpha=0.05, pending=None,
                     min_tail=MIN_TAIL_DAYS, min_days=MIN_DAYS):
    """Cluster share of book expected shortfall and of book variance. Pure.

    returns: DataFrame[date x holding] of GBP daily simple returns.
    weights: {holding: weight of NAV} for ALL holdings (cash is the unlisted remainder). Holdings
             without a returns column are reported under `missing` (with their weight).
    members: holdings in the cluster. pending: optional extra holdings (reporting only) for
             `es_share_pct_incl_pending`. Returns a dict; every share is in percent."""
    members = set(members)
    pending = set(pending or ())
    cols = [c for c in returns.columns if c in weights and weights[c] > 0]
    missing = [{"ticker": t, "weight_pct_nav": _pct(w)} for t, w in weights.items()
               if w > 0 and t not in cols]
    gaps = []
    if missing:
        gaps.append(f"{len(missing)} holding(s) without price history ({sum(m['weight_pct_nav'] for m in missing):.1f}% "
                    f"of NAV) are not in the tail or volatility figures")
    w_all = sum(w for w in weights.values() if w > 0)
    w_cl = sum(weights[t] for t in weights if t in members and weights[t] > 0)
    out = {"alpha": alpha, "weight_pct_nav": _pct(w_cl),
           "weight_pct_invested": _pct(w_cl / w_all) if w_all > 0 else None,
           "missing": missing, "gaps": gaps}
    df = returns[cols].dropna(how="all").fillna(0.0)
    n = len(df)
    out["n_days"] = n
    if n < 2 or not cols:
        gaps.append("no usable return history")
        out.update(status="degraded", n_tail_days=0, vol_share_pct=None, es_share_pct=None,
                   book_es_1d_pct=None, top_contributors=[])
        return out
    w = pd.Series({c: weights[c] for c in cols}, dtype=float)
    rp = df.mul(w, axis=1).sum(axis=1)
    k = max(int(math.ceil(alpha * n)), 1)
    tail = rp.nsmallest(k).index
    es_p = float(rp.loc[tail].mean())
    contrib = w * df.loc[tail].mean()                      # sums to es_p
    in_cl = [c for c in cols if c in members]
    in_pd = [c for c in cols if c in members or c in pending]
    var_p = float(rp.var())
    covs = df.apply(lambda s: float(np.cov(s.values, rp.values)[0, 1]))
    vol_contrib = w * covs / var_p if var_p > 0 else None  # sums to 1
    out["n_tail_days"] = k
    out["book_es_1d_pct"] = _pct(es_p)
    out["vol_share_pct"] = _pct(float(vol_contrib[in_cl].sum())) if vol_contrib is not None else None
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
         f"loss" + (f" ({vs:.0f}% of normal-times volatility)" if vs is not None else ""))
    if pend is not None:
        s += f"; {pend:.0f}% counting pending-classification names"
    return s + "."


def book_returns(book, period="2y"):
    """(returns DataFrame in the book's base currency, weights {ticker: w of NAV}, members, errs)
    from a portfolio_context.json dict. Network: yfinance + FX via common.to_base_prices."""
    nav, base = float(book["nav"]), book.get("base_currency", "GBP")
    errs, rets, weights = [], {}, {}
    for r in book.get("rows") or []:
        tk, gbp = r.get("ticker"), float(r.get("gbp") or 0.0)
        if not tk or gbp <= 0:
            continue
        weights[tk] = weights.get(tk, 0.0) + gbp / nav
        y = row_yahoo(r)
        px = safe(lambda y=y: to_base_prices(yf_history(y, period=period)["Close"], y, base, period=period),
                  tk, errs)
        if px is not None and len(px) > 2:
            rets[tk] = px.dropna().pct_change()
    return pd.DataFrame(rets), weights, errs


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
    df, weights, errs = book_returns(book, a.period)
    res = cluster_es_share(df, weights, members, a.alpha, pending=pending)
    res["cluster"] = a.cluster
    res["read"] = read_sentence(res, "AI" if a.cluster == "ai" else a.cluster)
    if errs:
        res["fetch_errors"] = errs
    order = ["status", "cluster", "alpha", "n_days", "n_tail_days", "weight_pct_nav", "weight_pct_invested",
             "vol_share_pct", "es_share_pct", "es_share_minus_weight_pp", "es_share_pct_incl_pending",
             "book_es_1d_pct", "top_contributors", "missing", "gaps", "read"]
    out = {k: res[k] for k in order if k in res}
    out.update({k: v for k, v in res.items() if k not in out})
    jprint(out)


if __name__ == "__main__":
    main_guard(main)
