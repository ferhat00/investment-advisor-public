"""Calibration scorecard: grade the committee's logged calls with proper scoring rules.

decision_scoring.py answers "did the price go the way the stance said?" (a binary hit rate in
local currency). This tool answers the questions that matter for a GBP book that could simply
hold an index:

  * benchmark-relative return IN GBP over the STATED horizon (Horizon-days, else Review-by),
    against three benchmarks: VWRP.L (primary -- the ISA-buyable global tracker), SPY, and a
    60/40 of VWRP.L + IGLT.L;
  * fixed 3 / 6 / 12-month checkpoints (91 / 182 / 365 days from the entry date) for EVERY entry, so
    evidence accrues whatever the entry's own horizon;
  * Brier score on `P-thesis` (a strictly proper rule: it rewards honest probabilities), with a
    reliability table and skill against the 0.25 score of always saying 50%. From
    decision_scoring.P12M_FROM `P-thesis` is the probability the call's direction is right over
    the 365 days from the entry (name vs the entry's Benchmark, GBP), resolved at day 365 whatever
    Horizon-days says (`p_thesis_basis: "12m"`); earlier entries keep the horizon-resolved meaning
    (`"horizon"`);
  * `skill`: the committee's 12-month Brier against the constant 0.5, against the single-shot
    `P-baseline` where one was logged, and a naive trailing-12-month momentum rule;
  * multiclass Brier on the `Scenarios` tree (which scenario's target was the price nearest to);
  * interval score on the `Fair-value` p25-p75 band;
  * WAIT-FOR entries, which the hit rate ignores: did the trigger fill, and was waiting better
    than buying at the reference price (the counterfactual)? Without this, measurement would
    reward never committing. `P-fill` (from P12M_FROM) is Brier-scored against "a price Trigger fired
    within 90 days of the entry";
  * multi-ticker entries as an equal-weight basket;
  * `Forecast:` lines (G-10): short-dated probabilities (a KPI at the next print, or 91-day GBP excess over the
    Benchmark above zero), Brier-scored as aggregate.forecasts (excess forecasts resolve from prices, event
    forecasts from a `Forecast-result:` line).

Only RESOLVED entries (horizon passed) enter the aggregates; open ones are listed as interim
marks (the fixed checkpoints and the 12-month Brier accrue on their own clocks). Every aggregate
carries n, a CLUSTER bootstrap confidence interval (tickers are the clusters: repeat calls on one name
are one piece of evidence), n_clusters and a Kish effective_n, plus by_theme and by_month (G-10: the same
three figures with the taxonomy cluster, then the entry month, as the cluster), and nothing here should be
used to reweight seats below ~30 resolved calls per seat: at that n the interval on a Brier
difference is about as wide as the skill gaps being looked for.

This is a prospective record only. Never "backtest" the committee on past dates: the model has
seen those prices.

CLI:
  python scorecard.py [--log ../DECISION_LOG.md] [--asof YYYY-MM-DD] [--since YYYY-MM-DD]
                      [--out-dir ../audits] [--no-png] [--trades trade_history.json]
"""
import argparse
import datetime
import math
import os
import re

import numpy as np
import pandas as pd

import decision_review as dr
import decision_scoring as ds
from common import jprint, main_guard, quote_currency, rnd, safe, to_base_prices, yahoo_symbol, yf_history
from vocab import FRESH_CAPITAL, INFO, LONGISH, SHORTISH, is_plausible_ticker

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
BASE = "GBP"
PRIMARY = "VWRP.L"
BENCHMARKS = {"VWRP.L": {"VWRP.L": 1.0}, "SPY": {"SPY": 1.0}, "60/40": {"VWRP.L": 0.6, "IGLT.L": 0.4}}
MIN_N = 10          # below this an aggregate is flagged, never hidden: n and the CI are always shown
SEAT_MIN_N = 30     # below this per-seat numbers must not drive any reweighting
BRIER_NO_SKILL = 0.25
CHECKPOINTS = (("3m", 91), ("6m", 182), ("12m", 365))   # fixed days from the entry date, every entry
MOMENTUM_DAYS = 365    # trailing window for the naive momentum rule
REF_PRICE_TOL = 0.05   # Ref-price further than this from the entry-date close is treated as stale/mistyped


# ------------------------------------------------------------------ scoring rules (pure)
def brier(p, y):
    """(p - y)^2 for a binary outcome y in {0, 1}. 0 is perfect, 0.25 is 'always 50%'."""
    return (float(p) - float(y)) ** 2


def multiclass_brier(ps, realised):
    """Sum over classes of (p_k - 1[k == realised])^2. Range 0..2; uniform over K scores 1 - 1/K."""
    return sum((float(p) - (1.0 if k == realised else 0.0)) ** 2 for k, p in ps.items())


def interval_score(lo, hi, y, alpha=0.5):
    """Gneiting & Raftery (2007) score for a central (1 - alpha) interval; lower is better.
    Width, plus a 2/alpha penalty per unit the outcome falls outside the band."""
    return (hi - lo) + (2.0 / alpha) * max(lo - y, 0.0) + (2.0 / alpha) * max(y - hi, 0.0)


def realised_bucket(price, scenarios):
    """Name of the scenario whose target is nearest the realised price, by log distance."""
    ok = [s for s in scenarios if s["target"] > 0 and price > 0]
    if not ok:
        return None
    return min(ok, key=lambda s: abs(math.log(price / s["target"])))["name"]


def bootstrap_ci(values, n=2000, seed=0, lo=2.5, hi=97.5):
    """Percentile bootstrap CI of the mean. None below 2 observations."""
    v = np.asarray([x for x in values if x is not None and np.isfinite(x)], dtype=float)
    if len(v) < 2:
        return None
    rng = np.random.default_rng(seed)
    means = v[rng.integers(0, len(v), size=(n, len(v)))].mean(axis=1)
    return [rnd(float(np.percentile(means, lo)), 4), rnd(float(np.percentile(means, hi)), 4)]


def effective_n(clusters):
    """Kish design-effect effective sample size from one cluster label per observation:
    (sum n_c)^2 / sum n_c^2, n_c = observations in cluster c. Equals n when every cluster has one."""
    counts = {}
    for c in clusters:
        counts[c] = counts.get(c, 0) + 1
    if not counts:
        return None
    return sum(counts.values()) ** 2 / sum(v * v for v in counts.values())


def cluster_bootstrap_ci(values, clusters, n=2000, seed=0, lo=2.5, hi=97.5):
    """Percentile CI of the pooled mean, resampling whole CLUSTERS (with replacement) rather than
    observations: repeat calls on one name move together, so an i.i.d. bootstrap is too narrow.
    `clusters[i]` labels values[i]. None below 2 clusters. Seeded, so reruns are identical."""
    groups = {}
    for x, c in zip(values, clusters):
        groups.setdefault(c, []).append(float(x))
    k = len(groups)
    if k < 2:
        return None
    sums = np.array([sum(g) for g in groups.values()])
    cnt = np.array([len(g) for g in groups.values()], dtype=float)
    idx = np.random.default_rng(seed).integers(0, k, size=(n, k))
    means = sums[idx].sum(axis=1) / cnt[idx].sum(axis=1)
    return [rnd(float(np.percentile(means, lo)), 4), rnd(float(np.percentile(means, hi)), 4)]


def _stat(values, baseline=None, clusters=None, themes=None, months=None):
    """n / mean / cluster-bootstrap ci95 / n_clusters / effective_n. `clusters` labels each value
    (default: every value is its own cluster, i.e. the plain i.i.d. bootstrap). `themes` / `months` (G-10), when
    given, add `by_theme` / `by_month`: the same ci95 / n_clusters / effective_n with the clusters taken as the
    taxonomy theme / the entry month instead of the ticker, because names in one theme or entered in one month
    move together."""
    if clusters is None:
        clusters = list(range(len(values)))
    n = len(values)
    th = list(themes) if themes is not None else [None] * n
    mo = list(months) if months is not None else [None] * n
    keep = [(float(x), c, t, m) for x, c, t, m in zip(values, clusters, th, mo) if x is not None and np.isfinite(x)]
    v, cl = [p[0] for p in keep], [p[1] for p in keep]
    out = {"n": len(v), "mean": rnd(float(np.mean(v)), 4) if v else None, "ci95": cluster_bootstrap_ci(v, cl),
           "n_clusters": len(set(cl)), "effective_n": rnd(effective_n(cl), 2)}
    for label, labels in (("by_theme", themes), ("by_month", months)):
        if labels is not None:
            lab = [p[2] if label == "by_theme" else p[3] for p in keep]
            out[label] = {"ci95": cluster_bootstrap_ci(v, lab), "n_clusters": len(set(lab)),
                          "effective_n": rnd(effective_n(lab), 2)}
    if len(v) < MIN_N:
        out["note"] = f"n<{MIN_N}: indicative only"
    if baseline is not None and v:
        out["skill_vs_no_skill"] = rnd(1.0 - float(np.mean(v)) / baseline, 3)
    return out


def _cl(r):
    """Cluster label of a scorecard row (set by score_one; the id is the fallback)."""
    return r.get("cluster") or r.get("id")


def _theme(r):
    """Theme label of a scorecard row (taxonomy cluster; ticker cluster when none; the id as last resort)."""
    return r.get("theme") or _cl(r)


def _month(r):
    """Entry month (YYYY-MM) of a scorecard row."""
    return r.get("entry_month") or str(r.get("date") or "")[:7] or r.get("id")


def _vstat(rows, fn, baseline=None):
    """_stat of fn(row) over scorecard rows, clustered by ticker, and (G-10) by theme and by entry month
    (by_theme / by_month in the result) when the rows carry those labels."""
    labelled = any(r.get("theme") or r.get("entry_month") for r in rows)
    return _stat([fn(r) for r in rows], baseline, [_cl(r) for r in rows],
                 [_theme(r) for r in rows] if labelled else None,
                 [_month(r) for r in rows] if labelled else None)


def p12_event_right(stance, excess_pct):
    """Is the 12-month P-thesis event true? 'The call's direction is right': long-ish, WAIT-FOR and WATCH
    (informational) stances -> the name beats the benchmark; short-ish stances (AVOID, SELL, EXIT, TRIM,
    PASS...) -> it underperforms, by the same flat rule as the main score. None for other stances."""
    if stance in SHORTISH:
        return ds.directional_call(stance, excess_pct) == "right"
    if stance in LONGISH or stance in INFO:
        return excess_pct > 0
    return None


def reliability(pairs, edges=(0.0, 0.2, 0.4, 0.6, 0.8, 1.0001)):
    """[(p, y)] -> rows {bin, n, mean_p, hit_freq}: calibrated when mean_p ~= hit_freq."""
    rows = []
    for a, b in zip(edges[:-1], edges[1:]):
        sel = [(p, y) for p, y in pairs if a <= p < b]
        if sel:
            rows.append({"bin": f"{a:.1f}-{min(b, 1.0):.1f}", "n": len(sel),
                         "mean_p": rnd(float(np.mean([p for p, _ in sel])), 3),
                         "hit_freq": rnd(float(np.mean([y for _, y in sel])), 3)})
    return rows


# ------------------------------------------------------------------ prices
def _window(series, d0, d1):
    """(return, date0, date1) between the last closes on/before d0 and d1; None if unavailable."""
    if series is None:
        return None
    s = series.dropna()
    a, b = s[s.index <= pd.Timestamp(d0)], s[s.index <= pd.Timestamp(d1)]
    if a.empty or b.empty or a.index[-1] >= b.index[-1]:
        return None
    p0, p1 = float(a.iloc[-1]), float(b.iloc[-1])
    if not (np.isfinite(p0) and np.isfinite(p1)) or p0 <= 0:
        return None
    return p1 / p0 - 1.0, a.index[-1].strftime("%Y-%m-%d"), b.index[-1].strftime("%Y-%m-%d")


def make_prices(earliest, errs):
    """-> fn(ticker) -> {'local': Series, 'gbp': Series} | None, memoised, one fetch per ticker.
    GBP conversion uses common.to_base_prices (venue-suffix currency, -1 session FX lag)."""
    period = ds._period_for(earliest - datetime.timedelta(days=MOMENTUM_DAYS + 15))   # + history for the momentum rule
    memo = {}

    def get(tk):
        if tk not in memo:
            def fetch():
                local = yf_history(tk, period)["Close"].dropna()
                return {"local": local, "gbp": to_base_prices(local, tk, BASE, period=period)}
            memo[tk] = safe(fetch, f"{tk} price/FX fetch", errs)
        return memo[tk]
    return get


def _bench_returns(prices, d0, d1):
    out = {}
    for name, comps in BENCHMARKS.items():
        tot, ok = 0.0, True
        for tk, w in comps.items():
            px = prices(tk)
            win = _window(px["gbp"], d0, d1) if px else None
            if win is None:
                ok = False
                break
            tot += w * win[0]
        out[name] = tot if ok else None
    return out


_PAREN = re.compile(r"\([^)]*\)")
_TICKER = re.compile(r"[A-Z0-9^][A-Z0-9.\-=^]{0,14}")


def split_tickers(raw):
    """-> (symbols, rejected) from a Ticker(s) line: parenthetical notes dropped ('ORCL (peers
    MSFT, NOW)' is ORCL), IBKR contract symbols mapped (NNND -> 0700.HK), lower-case prose
    ignored. Upper-case tokens that cannot be a symbol (vocab.is_plausible_ticker: 'ISIN',
    'CLUSTER', '2026', ...) go to `rejected` instead of being fetched."""
    out, rejected = [], []
    for tok in re.split(r"[,;/\s]+", _PAREN.sub(" ", raw or "")):
        if not tok or not _TICKER.fullmatch(tok):
            continue
        if tok == "BOOK":
            sym = "BOOK"
        elif not is_plausible_ticker(tok):
            if tok not in rejected:
                rejected.append(tok)
            continue
        else:
            sym = yahoo_symbol(tok)
        if sym not in out:
            out.append(sym)
    return out, rejected


def entry_tickers(raw):
    """Plausible Yahoo symbols from a Ticker(s) line (see split_tickers)."""
    return split_tickers(raw)[0]


def _close_on_or_before(series, d):
    if series is None:
        return None
    s = series.dropna()
    s = s[s.index <= pd.Timestamp(d)]
    return float(s.iloc[-1]) if len(s) else None


def _quote_label(tk):
    """Quote currency as yfinance reports it ('GBp' for pence-quoted .L lines)."""
    q = quote_currency(tk)
    return "GBp" if q == "GBP" else q


def _apply_ref_price(e, tk, px, entry_d, ret, row, gaps):
    """Re-base a single-name GBP return onto the typed Ref-price when it is usable: same quote
    currency and within REF_PRICE_TOL of the entry-date close. Otherwise keep the close (and say
    why when a Ref-price was present but rejected). The entry-date FX rate is assumed for the
    re-basing, so only the local start price changes."""
    val, units = ds.parse_ref_price(e.get("ref_price_raw"))
    if not val or val <= 0 or not units:
        return ret
    if not ds.ccy_matches(units, tk):
        gaps.append(f"ref_price: currency {units} does not match quote currency {_quote_label(tk)}; "
                    "entry close used")
        return ret
    close = _close_on_or_before(px["local"], entry_d)
    if not close or close <= 0:
        return ret
    drift = val / close - 1.0
    if abs(drift) > REF_PRICE_TOL:
        gaps.append(f"ref_price: Ref-price {val:g} differs {drift * 100:+.1f}% from the entry-date close "
                    f"{close:g} (stale or mistyped?); entry close used")
        return ret
    row["start_price_source"] = "ref_price"
    return (1.0 + ret) * close / val - 1.0


# ------------------------------------------------------------------ one entry
def _horizon_end(e):
    entry = datetime.date.fromisoformat(e["date"])
    v2 = e.get("v2") or {}
    if v2.get("horizon_days"):
        return entry + datetime.timedelta(days=v2["horizon_days"]), "Horizon-days"
    rb = dr.review_date(e)
    if rb and rb > entry:
        return rb, "Review-by"
    return None, None


def _asset_return(e, tickers, prices, d0, d1, rebase=True):
    """Mean GBP return of the entry's legs over [d0, d1] (None when no leg has a window); a single-name
    entry is re-based on its usable Ref-price exactly as the main score is, unless rebase=False."""
    rets = []
    for tk in tickers:
        px = prices(tk)
        win = _window(px["gbp"], d0, d1) if px else None
        if win is None:
            continue
        ret = win[0]
        if rebase and len(tickers) == 1:
            ret = _apply_ref_price(e, tk, px, d0, ret, {}, [])
        rets.append(ret)
    return float(np.mean(rets)) if rets else None


def _entry_bench_return(prices, bsym, d0, d1):
    """GBP return of the entry's own Benchmark over [d0, d1] (a standard benchmark key, or a fetched symbol)."""
    if bsym in BENCHMARKS:
        return _bench_returns(prices, d0, d1)[bsym]
    pxb = prices(bsym)
    win = _window(pxb["gbp"], d0, d1) if pxb else None
    return win[0] if win else None


def _checkpoints(e, row, tickers, prices, entry_d, asof_d):
    """Fixed 3m/6m/12m marks vs the primary benchmark for one scored entry (reuses the cached series).
    -> ({label: {...}}, {label: asset return})."""
    out, rets = {}, {}
    for label, days in CHECKPOINTS:
        end = entry_d + datetime.timedelta(days=days)
        if end > asof_d:
            out[label] = {"elapsed": False}
            continue
        a = _asset_return(e, tickers, prices, entry_d, end)
        b = _bench_returns(prices, entry_d, end)[PRIMARY]
        if a is None or b is None:
            out[label] = {"elapsed": True, "gap": "no GBP price window"}
            continue
        ex = (a - b) * 100
        call = ds.directional_call(row["stance"], ex)
        out[label] = {"elapsed": True, "return_gbp_pct": rnd(a * 100, 2), "excess_pct": rnd(ex, 2),
                      "right": (call == "right") if call else None}
        rets[label] = a
    return out, rets


_THEME_MAP = None


def theme_map():
    """{symbol: taxonomy cluster} from config/taxonomy.json via portfolio_context.CLUSTER (the one loader), keyed by
    the IBKR member name AND its Yahoo symbol (common.yahoo_symbol is the IBKR -> Yahoo map). {} if it cannot load."""
    global _THEME_MAP
    if _THEME_MAP is None:
        m = {}
        try:
            import portfolio_context as pc
            for k, v in pc.CLUSTER.items():
                m[k] = v
                m.setdefault(yahoo_symbol(k), v)
        except Exception:   # never let a taxonomy problem break the scorecard: fall back to ticker clusters
            m = {}
        _THEME_MAP = m
    return _THEME_MAP


def theme_of(tickers, fallback=None):
    """Theme of a row: the taxonomy cluster shared by all its tickers, 'mixed' when they differ or some are
    unplaced, the ticker cluster label (`fallback`) when a single ticker has no cluster."""
    tm = theme_map()
    found = []
    for tk in tickers:
        found.append(tm.get(tk) or tm.get(tk.rsplit(".", 1)[0]))
    if found and all(found) and len(set(found)) == 1:
        return found[0]
    if len(tickers) == 1:
        return fallback or tickers[0]
    return "mixed" if tickers else None


def score_forecasts(e, row, tickers, prices, asof_d):
    """G-10: score the entry's `Forecast:` lines. `excess` forecasts resolve from prices once `by` has passed
    (GBP excess of the single ticker over the entry's Benchmark, entry date to `by`; missing prices -> unresolved
    plus a gap); `event` forecasts resolve from their `Forecast-result:` line. brier = (p - hit)^2.
    -> [{id, kind, p, by, resolved, hit, brier, ...}] carrying the row's cluster / theme / entry_month."""
    v2 = e.get("v2") or {}
    out = []
    for f in v2.get("forecasts", []):
        item = {"id": f["id"], "kind": f["kind"], "p": f["p"], "by": f["by"], "resolved": False, "hit": None,
                "brier": None, "cluster": row.get("cluster") or row.get("id"), "theme": row.get("theme"),
                "entry_month": row.get("entry_month")}
        if f["kind"] == "event":
            res = (v2.get("forecast_results") or {}).get(f["id"])
            if res is not None:
                item.update(resolved=True, hit=res["hit"], brier=rnd(brier(f["p"], 1.0 if res["hit"] else 0.0), 4),
                            result_date=res["date"])
        else:
            by = datetime.date.fromisoformat(f["by"])
            gaps = row.setdefault("gaps", [])
            try:
                entry_d = datetime.date.fromisoformat(e["date"])
            except (KeyError, ValueError):
                entry_d = None
            if by <= asof_d and entry_d is not None and len(tickers) == 1 and tickers[0] != "BOOK":
                bsym = (v2.get("benchmark") or PRIMARY).strip().upper()
                a = _asset_return(e, tickers, prices, entry_d, by)
                b = _entry_bench_return(prices, bsym, entry_d, by)
                if a is None or b is None:
                    gaps.append(f"forecast {f['id']}: no GBP price window to {f['by']} for {tickers[0]} or {bsym}; not scored")
                else:
                    ex = (a - b) * 100
                    hit = ex > 0 if f["op"] == ">" else ex < 0
                    item.update(resolved=True, hit=hit, brier=rnd(brier(f["p"], 1.0 if hit else 0.0), 4),
                                excess_pct=rnd(ex, 2), benchmark=bsym)
            elif by <= asof_d:
                gaps.append(f"forecast {f['id']}: excess needs exactly one non-BOOK ticker; not scored")
        out.append(item)
    return out


def score_one(e, asof, prices):
    """Scorecard row for one parsed entry (see _score_core), plus the theme / entry_month cluster labels and the
    scored `forecasts` (G-10)."""
    row = _score_core(e, asof, prices)
    row["entry_month"] = str(e.get("date") or "")[:7] or None
    tickers = [t for t in split_tickers(e.get("tickers"))[0] if t != "BOOK"]
    row["theme"] = theme_of(tickers, row.get("cluster")) if tickers else None
    if (e.get("v2") or {}).get("forecasts"):
        row["forecasts"] = score_forecasts(e, row, tickers, prices, datetime.date.fromisoformat(asof))
    return row


def _score_core(e, asof, prices):
    """Scorecard row for one parsed entry. `prices(ticker) -> {'local','gbp'} | None`."""
    row = {"id": e["id"], "date": e["date"], "tickers": e.get("tickers"),
           "stance": ds.stance_token(e.get("stance_raw")), "type": e.get("type")}
    v2_ = e.get("v2") or {}
    row["run_mode"] = e.get("run_mode") or v2_.get("run_mode")
    row["model"] = e.get("model") or v2_.get("model")
    row["edge"] = e.get("edge") or v2_.get("edge")
    row["source"] = e.get("source") or v2_.get("source")
    st_out = ds.outcome_state(e.get("outcome_raw"))
    if st_out:
        row["outcome_state"] = st_out
    tickers, rejected = split_tickers(e.get("tickers"))
    gaps = row["gaps"] = [f"non-ticker token: {t}" for t in rejected]
    if tickers:   # cluster for the bootstrap: the name (a basket: its sorted ticker tuple)
        row["cluster"] = tickers[0] if len(tickers) == 1 else "+".join(sorted(tickers))
    if not tickers and rejected:
        row["status"] = "skipped"
        row["gap"] = "; ".join(gaps)
        return row
    if not tickers or "BOOK" in tickers:
        row["status"] = "skipped"
        row["gap"] = "no price-scorable ticker (process or book-level entry)"
        return row
    try:
        entry_d = datetime.date.fromisoformat(e["date"])
    except (KeyError, ValueError):
        row["status"], row["gap"] = "skipped", "unusable entry date"
        return row
    asof_d = datetime.date.fromisoformat(asof)
    end, src = _horizon_end(e)
    row["horizon_end"], row["horizon_source"] = (end.isoformat() if end else None), src
    resolved = bool(end and end <= asof_d)
    score_d = end if resolved else asof_d
    row["resolved"] = resolved
    if score_d <= entry_d:
        row["status"], row["gap"] = "skipped", "no elapsed time since the entry"
        return row

    v2 = e.get("v2") or {}
    rets, leg_gaps, dates = [], [], None
    row["start_price_source"] = "entry_close"
    for tk in tickers:
        px = prices(tk)
        win = _window(px["gbp"], entry_d, score_d) if px else None
        if win is None:
            leg_gaps.append(f"no GBP price window for {tk}")
            continue
        ret = win[0]
        if len(tickers) == 1:   # one Ref-price only describes a single-name entry
            ret = _apply_ref_price(e, tk, px, entry_d, ret, row, gaps)
        rets.append(ret)
        dates = dates or (win[1], win[2])
    if not rets:
        gaps.extend(leg_gaps)
        row["status"], row["gap"] = "skipped", "; ".join(leg_gaps)
        return row
    gaps.extend(leg_gaps)
    if leg_gaps:
        row["gap"] = "; ".join(leg_gaps)
    asset = float(np.mean(rets))
    row["basket_n"] = len(rets) if len(tickers) > 1 else None
    row["score_window"] = list(dates)
    row["return_gbp_pct"] = rnd(asset * 100, 2)
    bench = _bench_returns(prices, entry_d, score_d)
    row["benchmarks"] = {}
    for name, b in bench.items():
        if b is None:
            row["benchmarks"][name] = {"gap": "no GBP price window"}
            continue
        ex = (asset - b) * 100
        call = ds.directional_call(row["stance"], ex)
        row["benchmarks"][name] = {"return_gbp_pct": rnd(b * 100, 2), "excess_pct": rnd(ex, 2),
                                   "right": (call == "right") if call else None}
    prim = row["benchmarks"].get(PRIMARY, {})
    row["excess_pct"] = prim.get("excess_pct")
    row["right"] = prim.get("right")
    # the entry's own `Benchmark:` line (default: the primary); reuse a fetched series when it is one
    bsym = (v2.get("benchmark") or PRIMARY).strip().upper()
    row["benchmark_entry"] = bsym
    if bsym in bench:
        b_ent = bench[bsym]
    else:
        pxb = prices(bsym)
        winb = _window(pxb["gbp"], entry_d, score_d) if pxb else None
        b_ent = winb[0] if winb else None
    if b_ent is None:
        gaps.append(f"benchmark {bsym}: no GBP price window; entry-benchmark excess not scored")
    else:
        ex_e = (asset - b_ent) * 100
        call_e = ds.directional_call(row["stance"], ex_e)
        row["benchmark_entry_return_gbp_pct"] = rnd(b_ent * 100, 2)
        row["excess_entry_pct"] = rnd(ex_e, 2)
        row["right_entry"] = (call_e == "right") if call_e else None
    row["status"] = "scored"
    basis = row["p_thesis_basis"] = ds.p_thesis_basis(e["id"])
    row["checkpoints"], cp_rets = _checkpoints(e, row, tickers, prices, entry_d, asof_d)
    if basis == "12m":
        # trailing-12m momentum rule input (needs price history before the entry; else skipped)
        d_m = entry_d - datetime.timedelta(days=MOMENTUM_DAYS)
        tr_a = _asset_return(e, tickers, prices, d_m, entry_d, rebase=False)
        tr_b = _bench_returns(prices, d_m, entry_d)[PRIMARY]
        if tr_a is None or tr_b is None:
            row["momentum_12m"] = {"skipped": "no price history 12 months before the entry"}
        else:
            row["momentum_12m"] = {"trailing_excess_pct": rnd((tr_a - tr_b) * 100, 2),
                                   "predicts_beat": (tr_a - tr_b) > 0}
        if v2.get("p_thesis") is not None:
            end12 = entry_d + datetime.timedelta(days=ds.P12M_DAYS)
            p12 = row["p12m"] = {"p": v2["p_thesis"], "end": end12.isoformat(), "resolved": end12 <= asof_d}
            if v2.get("p_baseline") is not None:
                p12["p_baseline"] = v2["p_baseline"]
            if p12["resolved"]:
                a12 = cp_rets.get("12m")
                b12 = _entry_bench_return(prices, bsym, entry_d, end12)
                if a12 is None or b12 is None:
                    gaps.append(f"p_thesis 12m: no GBP price window to day {ds.P12M_DAYS} for the name or {bsym}; not scored")
                else:
                    ex12 = (a12 - b12) * 100
                    ok = p12_event_right(row["stance"], ex12)
                    if ok is not None:
                        p12.update(excess_pct=rnd(ex12, 2), right=ok, benchmark=bsym,
                                   brier=rnd(brier(v2["p_thesis"], 1.0 if ok else 0.0), 4))
                        if v2.get("p_baseline") is not None:
                            p12["brier_baseline"] = rnd(brier(v2["p_baseline"], 1.0 if ok else 0.0), 4)
                        row["p_thesis"], row["brier"] = v2["p_thesis"], p12["brier"]
                        row["brier_event"] = f"12m: call direction right on GBP excess vs {bsym} at day {ds.P12M_DAYS}"

    # --- WAIT-FOR: fill + counterfactual ---------------------------------------------
    if row["stance"] == "WAIT-FOR" and len(tickers) == 1:
        lines = [t for t in v2.get("triggers", []) if t.get("kind") == "price"]
        from_prose = False
        if not lines:
            lines, from_prose = dr.prose_triggers(e), True
        if lines:
            fills = []
            for ln in lines:
                px = prices(ln["ticker"])
                r = dr.eval_price_line(ln, px["local"] if px else None, entry_d, score_d)
                if r.get("fired"):
                    fills.append(r["first_date"])
            filled = bool(fills)
            wf = {"filled": filled, "first_fill": min(fills) if fills else None,
                  "levels": [ln["raw"] for ln in lines], "parsed_from_prose": from_prose or None,
                  "buy_now_return_gbp_pct": rnd(asset * 100, 2)}
            wait_ret = 0.0   # never filled: the money sat in cash
            if filled:
                px = prices(tickers[0])
                win = _window(px["gbp"], datetime.date.fromisoformat(wf["first_fill"]), score_d) if px else None
                wait_ret = win[0] if win else 0.0
            wf["wait_return_gbp_pct"] = rnd(wait_ret * 100, 2)
            wf["waiting_gain_pct"] = rnd((wait_ret - asset) * 100, 2)   # > 0: waiting beat buying now
            row["wait_for"] = wf
            if basis == "12m" and v2.get("p_fill") is not None:
                # P-fill: did a price Trigger fire within FILL_WINDOW_DAYS of the entry date?
                fill_end = entry_d + datetime.timedelta(days=ds.FILL_WINDOW_DAYS)
                f_ok, f_gap, f_hit = fill_end <= asof_d, False, False
                for ln in lines:
                    px = prices(ln["ticker"])
                    r = dr.eval_price_line(ln, px["local"] if px else None, entry_d, min(fill_end, asof_d))
                    f_hit = f_hit or bool(r.get("fired"))
                    f_gap = f_gap or r.get("fired") is None
                wf.update(p_fill=v2["p_fill"], fill_window_days=ds.FILL_WINDOW_DAYS, fill_resolved=f_ok,
                          filled_in_window=f_hit)
                if f_ok and (f_hit or not f_gap):
                    wf["p_fill_brier"] = rnd(brier(v2["p_fill"], 1.0 if f_hit else 0.0), 4)
                elif f_ok:
                    gaps.append("p_fill: a Trigger line had no price data / unusable currency; fill not scored")
            if v2.get("p_thesis") is not None and resolved and basis == "horizon":
                row["p_thesis"] = v2["p_thesis"]
                row["brier"] = rnd(brier(v2["p_thesis"], 1.0 if filled else 0.0), 4)
                row["brier_event"] = "trigger filled before the horizon"
        else:
            row["wait_for"] = {"gap": "no Trigger line and no price level parseable from the Stance line"}

    # --- probability scores (resolved only) -----------------------------------------
    if resolved and basis == "horizon" and row["right"] is not None and v2.get("p_thesis") is not None:
        row["p_thesis"] = v2["p_thesis"]
        row["brier"] = rnd(brier(v2["p_thesis"], 1.0 if row["right"] else 0.0), 4)
        row["brier_event"] = f"graded right on excess return vs {PRIMARY}"
    if resolved and len(tickers) == 1 and (v2.get("scenarios") or v2.get("fair_value")):
        px = prices(tickers[0])
        s = px["local"][px["local"].index <= pd.Timestamp(score_d)] if px else None
        last = float(s.iloc[-1]) if s is not None and len(s) else None
        if last and v2.get("scenarios") and not ds.ccy_matches(v2["scenario_ccy"], tickers[0]):
            gaps.append(f"scenarios: currency {v2['scenario_ccy']} does not match quote currency "
                        f"{_quote_label(tickers[0])}; not scored")
        if last and v2.get("scenarios") and ds.ccy_matches(v2["scenario_ccy"], tickers[0]):
            got = realised_bucket(last, v2["scenarios"])
            ps = {x["name"]: x["p"] for x in v2["scenarios"]}
            row["scenario"] = {"realised": got, "price": rnd(last, 4), "p_assigned": ps.get(got),
                               "brier_multiclass": rnd(multiclass_brier(ps, got), 4),
                               "no_skill": rnd(1.0 - 1.0 / len(ps), 4)}
        fv = v2.get("fair_value")
        if last and fv and not ds.ccy_matches(fv["ccy"], tickers[0]):
            gaps.append(f"fair_value: currency {fv['ccy']} does not match quote currency "
                        f"{_quote_label(tickers[0])}; not scored")
        if last and fv and ds.ccy_matches(fv["ccy"], tickers[0]) and fv["p50"] > 0:
            sc = interval_score(fv["p25"], fv["p75"], last) / fv["p50"]
            row["fair_value"] = {"inside_band": fv["p25"] <= last <= fv["p75"], "price": rnd(last, 4),
                                 "interval_score_rel": rnd(sc, 4),
                                 "band_width_rel": rnd((fv["p75"] - fv["p25"]) / fv["p50"], 4)}
    return row


# ------------------------------------------------------------------ aggregate
def aggregate(rows):
    res = [r for r in rows if r.get("status") == "scored" and r.get("resolved")]
    directional = [r for r in res if r.get("right") is not None]
    out = {"resolved": len(res), "open_interim": sum(1 for r in rows if r.get("status") == "scored" and not r.get("resolved")),
           "skipped": sum(1 for r in rows if r.get("status") == "skipped")}
    by_bench = {}
    for name in BENCHMARKS:
        rs = [r for r in directional if r["benchmarks"].get(name, {}).get("right") is not None]
        by_bench[name] = {"hit_rate": _vstat(rs, lambda r: 1.0 if r["benchmarks"][name]["right"] else 0.0),
                          "mean_excess_pct": _vstat(rs, lambda r: r["benchmarks"][name]["excess_pct"])}
    out["directional_vs_benchmark"] = by_bench
    fresh = [r for r in directional if r["stance"] in FRESH_CAPITAL and r.get("excess_pct") is not None]
    out["passive_index_regret"] = dict(_vstat(fresh, lambda r: r["excess_pct"]), meaning=(
        f"mean GBP excess return of fresh-capital calls (BUY, ADD) over {PRIMARY}; "
        "below zero means the index would have done better"))
    holds = [r for r in directional if r["stance"] == "HOLD" and r.get("excess_pct") is not None]
    out["passive_index_regret_hold"] = dict(_vstat(holds, lambda r: r["excess_pct"]), meaning=(
        f"mean GBP excess return of HOLD calls over {PRIMARY}; kept apart from fresh capital because "
        "a HOLD is a decision not to sell, with no new money at stake"))
    ent = [r for r in res if r.get("right_entry") is not None]
    out["directional_vs_entry_benchmark"] = {
        "hit_rate": _vstat(ent, lambda r: 1.0 if r["right_entry"] else 0.0),
        "mean_excess_pct": _vstat(ent, lambda r: r["excess_entry_pct"]),
        "by_benchmark": {b: sum(1 for r in ent if r["benchmark_entry"] == b)
                         for b in sorted({r["benchmark_entry"] for r in ent})}}
    out["unscored_gaps"] = {k: sum(1 for r in res if any(g.startswith(k + ":") for g in r.get("gaps", [])))
                            for k in ("scenarios", "fair_value")}
    by_stance = {}
    for r in directional:
        by_stance.setdefault(r["stance"], []).append(r)
    out["by_stance"] = {k: {"hit_rate": _vstat(v, lambda r: 1.0 if r["right"] else 0.0),
                            "mean_excess_pct": _vstat(v, lambda r: r["excess_pct"])}
                        for k, v in sorted(by_stance.items())}
    # attributable record (G-11, G-14a): the same hit-rate / excess stats, split by how, by which model, and by the
    # claimed edge and idea source of the call
    for label, field in (("by_run_mode", "run_mode"), ("by_model", "model"),
                         ("by_edge", "edge"), ("by_source", "source")):
        grp = {}
        for r in directional:
            grp.setdefault(r.get(field) or "unrecorded", []).append(r)
        out[label] = {k: {"hit_rate": _vstat(v, lambda r: 1.0 if r["right"] else 0.0),
                          "mean_excess_pct": _vstat(v, lambda r: r["excess_pct"])}
                      for k, v in sorted(grp.items())}
    # P-thesis Brier: horizon-basis rows resolve at their own horizon (as before); 12m-basis rows at day 365
    scored = [r for r in rows if r.get("status") == "scored"]
    leg = [r for r in directional if r.get("brier") is not None and r.get("p_thesis_basis") != "12m"]
    p12 = [r for r in scored if (r.get("p12m") or {}).get("brier") is not None]
    pairs = ([(r["p_thesis"], 1.0 if r["right"] else 0.0) for r in leg]
             + [(r["p12m"]["p"], 1.0 if r["p12m"]["right"] else 0.0) for r in p12])
    out["brier"] = dict(_vstat(leg + p12, lambda r: r["brier"], BRIER_NO_SKILL),
                        no_skill=BRIER_NO_SKILL, reliability=reliability(pairs),
                        by_basis={"horizon": len(leg), "12m": len(p12)})
    out["checkpoints"] = {}
    for label, days in CHECKPOINTS:
        have = [r for r in scored if (r.get("checkpoints") or {}).get(label, {}).get("excess_pct") is not None]
        hit = [r for r in have if r["checkpoints"][label].get("right") is not None]
        out["checkpoints"][label] = {
            "days": days, "elapsed": len(have),
            "hit_rate": _vstat(hit, lambda r: 1.0 if r["checkpoints"][label]["right"] else 0.0),
            "mean_excess_pct": _vstat(have, lambda r: r["checkpoints"][label]["excess_pct"])}
    out["skill"] = _skill(p12)
    out["forecasts"] = _forecast_stats(rows)
    sc = [r for r in res if r.get("scenario")]
    out["scenarios"] = dict(_vstat(sc, lambda r: r["scenario"]["brier_multiclass"]),
                            mean_no_skill=rnd(float(np.mean([r["scenario"]["no_skill"] for r in sc])), 4) if sc else None,
                            realised_counts={k: sum(1 for r in sc if r["scenario"]["realised"] == k)
                                             for k in sorted({r["scenario"]["realised"] for r in sc})})
    fv_rows = [r for r in res if r.get("fair_value")]
    fv = [r["fair_value"] for r in fv_rows]
    out["fair_value_band"] = dict(_vstat(fv_rows, lambda r: r["fair_value"]["interval_score_rel"]),
                                  coverage=rnd(float(np.mean([f["inside_band"] for f in fv])), 3) if fv else None,
                                  nominal_coverage=0.5)
    wf_rows = [r for r in res if r.get("wait_for") and "filled" in r["wait_for"]]
    wf = [r["wait_for"] for r in wf_rows]
    fb = [r for r in scored if (r.get("wait_for") or {}).get("p_fill_brier") is not None]
    out["wait_for"] = {"n": len(wf), "fill_rate": rnd(float(np.mean([w["filled"] for w in wf])), 3) if wf else None,
                       "parsed_from_prose": sum(1 for w in wf if w.get("parsed_from_prose")),
                       "waiting_gain_pct": dict(_vstat(wf_rows, lambda r: r["wait_for"]["waiting_gain_pct"]), meaning=(
                           "wait-path return minus buy-at-reference return, GBP; below zero means waiting cost money")),
                       # P-fill vs "a price Trigger fired within FILL_WINDOW_DAYS"; entries before P12M_FROM have no P-fill
                       "fill_brier": dict(_vstat(fb, lambda r: r["wait_for"]["p_fill_brier"], BRIER_NO_SKILL),
                                          window_days=ds.FILL_WINDOW_DAYS)}
    return out


def _forecast_stats(rows):
    """Short-dated `Forecast:` evidence (G-10), pooled over ALL rows (resolved or not): one Brier value per
    resolved forecast, labelled with its row's ticker cluster / theme / entry month for the cluster bootstraps."""
    fcs = [f for r in rows for f in (r.get("forecasts") or [])]
    done = [f for f in fcs if f.get("resolved") and f.get("brier") is not None]

    def stat(sel):
        return _stat([f["brier"] for f in sel], BRIER_NO_SKILL, [f.get("cluster") or f["id"] for f in sel],
                     [f.get("theme") or f.get("cluster") or f["id"] for f in sel],
                     [f.get("entry_month") or "unknown" for f in sel])

    return dict(stat(done), n_stated=len(fcs), n_resolved=len(done), no_skill=BRIER_NO_SKILL,
                by_kind={k: dict(stat([f for f in done if f["kind"] == k]),
                                 n_stated=sum(1 for f in fcs if f["kind"] == k))
                         for k in ("excess", "event")})


def _skill(p12):
    """Committee vs baselines over entries with a RESOLVED 12-month P-thesis (rows carry p12m.brier)."""
    n = len(p12)
    out = {"basis": "12m", "n": n,
           "brier_committee": _vstat(p12, lambda r: r["p12m"]["brier"], BRIER_NO_SKILL),
           "brier_constant_0.5": BRIER_NO_SKILL}
    out["brier_skill_vs_constant"] = out["brier_committee"].get("skill_vs_no_skill")
    both = [r for r in p12 if r["p12m"].get("brier_baseline") is not None]
    c_on = _vstat(both, lambda r: r["p12m"]["brier"])
    b_on = _vstat(both, lambda r: r["p12m"]["brier_baseline"])
    diff = _vstat(both, lambda r: r["p12m"]["brier"] - r["p12m"]["brier_baseline"])
    out["baseline"] = {"n": len(both), "brier_committee_same_entries": c_on, "brier_baseline": b_on,
                       "paired_diff_committee_minus_baseline": dict(diff, meaning="below zero: the committee beat the single-shot baseline"),
                       "brier_skill_vs_baseline": (rnd(1.0 - c_on["mean"] / b_on["mean"], 3)
                                                   if both and b_on["mean"] else None)}
    use = [r for r in p12 if "predicts_beat" in (r.get("momentum_12m") or {})
           and r["checkpoints"].get("12m", {}).get("excess_pct") is not None]
    out["momentum_rule"] = dict(
        _vstat(use, lambda r: 1.0 if r["momentum_12m"]["predicts_beat"] == (r["checkpoints"]["12m"]["excess_pct"] > 0) else 0.0),
        skipped=n - len(use), meaning=(
            f"hit rate of 'beats {PRIMARY} over the next 12 months iff the trailing-12-month GBP excess vs {PRIMARY} "
            "was positive'; skipped = entries without 12 months of price history before the entry"))
    out["committee_hit_rate_12m"] = _vstat(p12, lambda r: 1.0 if r["p12m"]["right"] else 0.0)
    if n < MIN_N:
        out["note"] = f"n<{MIN_N}: indicative only"
    return out


def by_seat(entries, rows):
    """Per-seat directional record on resolved committee runs (excess vs the primary benchmark)."""
    # legacy ids repeat (DEC-054 etc. with different tickers), so key on (id, tickers)
    idx = {(r["id"], r.get("tickers")): r for r in rows if r.get("status") == "scored" and r.get("resolved")}
    seats = {}
    for e in entries:
        v2, r = e.get("v2") or {}, idx.get((e["id"], e.get("tickers")))
        if not r or not v2.get("seats") or v2.get("run_mode") != "committee" or r.get("excess_pct") is None:
            continue
        for seat, (stance, _conv) in v2["seats"].items():
            c = ds.seat_call(stance, r["excess_pct"])
            if c is not None:
                seats.setdefault(seat, []).append((1.0 if c == "right" else 0.0, _cl(r), _theme(r), _month(r)))
    out = {}
    for seat, vc in sorted(seats.items()):
        v = [x[0] for x in vc]
        out[seat] = _stat(v, None, [x[1] for x in vc], [x[2] for x in vc], [x[3] for x in vc])
        if len(v) < SEAT_MIN_N:
            out[seat]["note"] = f"n<{SEAT_MIN_N}: do not reweight this seat on this"
    return out


# ------------------------------------------------------------------ output
def build(log, asof, since=None, prices=None, errs=None):
    errs = [] if errs is None else errs
    entries = [e for e in ds.parse_log(log) if e.get("tickers") and (not since or e["date"] >= since)]
    if prices is None:
        dates = [datetime.date.fromisoformat(e["date"]) for e in entries]
        prices = make_prices(min(dates) if dates else datetime.date.fromisoformat(asof), errs)
    rows = [score_one(e, asof, prices) for e in entries]
    return {"asof": asof, "base_currency": BASE, "primary_benchmark": PRIMARY,
            "benchmarks": {k: v for k, v in BENCHMARKS.items()},
            "aggregate": aggregate(rows), "by_seat": by_seat(entries, rows), "entries": rows,
            "caveats": [
                "prospective record only: never score the committee on dates before the call was logged",
                "returns are in GBP from the typed Ref-price when it is in the quote currency and within 5% of "
                "the entry-date close (start_price_source), else from the entry-date close, to the "
                "horizon; currency comes from the venue suffix, so a USD-quoted .L line is treated as GBP",
                f"aggregates use resolved entries only; below n={MIN_N} they are indicative, and no seat should be "
                f"reweighted below n={SEAT_MIN_N}",
                "WAIT-FOR levels marked parsed_from_prose were read from the Stance line by regex, not a Trigger line",
                "intervals are CLUSTER bootstraps over tickers (a basket is one cluster): repeat calls on one name are "
                "one piece of evidence, so n_clusters and effective_n (Kish) say how many independent calls there really are",
                f"from {ds.P12M_FROM} P-thesis is the probability the call's direction is right over {ds.P12M_DAYS} days "
                "(p_thesis_basis '12m', resolved at day 365 whatever Horizon-days says); earlier entries keep their "
                "horizon-resolved meaning ('horizon'); checkpoints 3m/6m/12m are fixed at 91/182/365 days for every entry",
            ],
            "errors": errs or None}


def write_png(rep, path):
    """Reliability diagram + excess-return bars. Returns the path, or None if nothing to draw."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    rows = [r for r in rep["entries"] if r.get("status") == "scored" and r.get("resolved")
            and r.get("excess_pct") is not None and r.get("right") is not None]
    if not rows:
        return None
    rel = rep["aggregate"]["brier"]["reliability"]
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.2))
    ax = axes[0]
    ax.plot([0, 1], [0, 1], color="#888888", lw=1, ls="--", label="perfect calibration")
    if rel:
        ax.plot([b["mean_p"] for b in rel], [b["hit_freq"] for b in rel], marker="o", color="#1f4e79")
        for b in rel:
            ax.annotate(f"n={b['n']}", (b["mean_p"], b["hit_freq"]), textcoords="offset points", xytext=(5, 5), fontsize=8)
    else:
        ax.text(0.5, 0.5, "no resolved entries with P-thesis yet", ha="center", va="center", fontsize=9, color="#666666")
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.set_xlabel("stated P-thesis")
    ax.set_ylabel("frequency graded right")
    ax.set_title("Reliability")
    ax = axes[1]
    ex = sorted(r["excess_pct"] for r in rows)
    ax.bar(range(len(ex)), ex, color=["#1f4e79" if x >= 0 else "#b03a2e" for x in ex], width=1.0)
    ax.axhline(0, color="#333333", lw=0.8)
    ax.set_xticks([])
    ax.set_ylabel(f"GBP excess return vs {rep['primary_benchmark']} (%)")
    ax.set_title(f"Resolved directional calls, sorted (n={len(ex)})")
    fig.suptitle(f"Committee scorecard, as of {rep['asof']}", fontsize=11)
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return path


def _md_stat(x, pct=False, signed=False):
    """'mean (n=.., 95% CI lo to hi)' for a stats dict from ci(); 'n=0' when nothing is resolved."""
    if not isinstance(x, dict) or not x.get("n"):
        return "n=0 (nothing resolved yet)"
    m, c = x.get("mean"), x.get("ci95")
    f = (lambda v: f"{v * 100:.1f}%") if pct else (lambda v: f"{v:+.2f}" if signed else f"{v:.3f}")
    out = f"{f(m)} (n={x['n']}" if m is not None else f"n/a (n={x['n']}"
    if isinstance(c, (list, tuple)) and len(c) == 2 and None not in c:
        out += f", 95% CI {f(c[0])} to {f(c[1])}"
    return out + (f"; {x['note']}" if x.get("note") else "") + ")"


def render_md(rep, seat=None, max_seats=40):
    """Markdown summary of a scorecard report (and optionally a seat_value report) for the monthly issue
    comment. Pure: reads the two dicts, nothing else."""
    agg = rep.get("aggregate") or {}
    bench = rep.get("primary_benchmark") or "benchmark"
    skill = agg.get("skill") or {}
    base = skill.get("baseline") or {}
    L = [f"# Committee scorecard, {rep.get('asof')}", "",
         f"Entries resolved {agg.get('resolved', 0)}, open (interim) {agg.get('open_interim', 0)}, "
         f"skipped {agg.get('skipped', 0)}. Base currency {rep.get('base_currency')}, benchmark {bench}.", "",
         "| Measure | Value |", "|---|---|"]
    d = (agg.get("directional_vs_benchmark") or {}).get(bench) or {}
    rows = [("Directional hit rate vs " + bench, _md_stat(d.get("hit_rate"), pct=True)),
            ("Mean excess return vs " + bench + " (%)", _md_stat(d.get("mean_excess_pct"), signed=True)),
            ("Fresh-capital calls (BUY/ADD) vs " + bench + " (%)", _md_stat(agg.get("passive_index_regret"), signed=True)),
            ("HOLD calls vs " + bench + " (%)", _md_stat(agg.get("passive_index_regret_hold"), signed=True)),
            (f"Brier, committee ({skill.get('basis', '12m')})", _md_stat(skill.get("brier_committee"))),
            ("Brier, committee on entries with a baseline", _md_stat(base.get("brier_committee_same_entries"))),
            ("Brier, single-shot baseline (P-baseline)", _md_stat(base.get("brier_baseline"))),
            ("Committee minus baseline (below 0: committee better)",
             _md_stat(base.get("paired_diff_committee_minus_baseline"), signed=True))]
    wf = agg.get("wait_for") or {}
    if wf.get("n"):
        rows.append(("WAIT-FOR fill rate", f"{wf.get('fill_rate', 0) * 100:.1f}% (n={wf['n']})"))
        rows.append(("Waiting gain vs buying at reference (%)", _md_stat(wf.get("waiting_gain_pct"), signed=True)))
    L += [f"| {k} | {v} |" for k, v in rows] + [""]
    if rep.get("errors"):
        L += [f"Errors: {len(rep['errors'])} (see the JSON artifact).", ""]
    if seat:
        seats = seat.get("seats") or {}
        L += [f"## Seat value ({seat.get('runs_with_reports', 0)} runs with reports)", "",
              "| Seat | Group | Runs | Dissent rate | Final went seat's way | FV duplicate rate | Small n |",
              "|---|---|---|---|---|---|---|"]
        pct = lambda v: f"{v * 100:.0f}%" if isinstance(v, (int, float)) else ""
        for name, r in sorted(seats.items(), key=lambda kv: -(kv[1].get("runs") or 0))[:max_seats]:
            L.append(f"| {name} | {r.get('group', '')} | {r.get('runs', 0)} | {pct(r.get('dissent_rate'))} | "
                     f"{pct(r.get('dissent_and_final_went_seat_way'))} | {pct(r.get('fv_duplicate_rate'))} | "
                     f"{'yes' if r.get('small_n') else ''} |")
        L += ["", "Seat rates are a proxy: seats are mostly one model under different personas, so dissent and "
              "agreement are correlated (see `read_me` in the JSON).", ""]
    L += ["The JSON reports are attached to the workflow run as an artifact. Committing a refreshed "
          "`audits/scorecard-*.json` stays a local step.", ""]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="Calibration scorecard for the decision log")
    ap.add_argument("--log", default=os.path.join(ROOT, "DECISION_LOG.md"))
    ap.add_argument("--asof", default=None)
    ap.add_argument("--since", default=None, help="only entries dated on/after YYYY-MM-DD")
    ap.add_argument("--out-dir", default=None, help="write scorecard-<asof>.json (+ .png) here, e.g. ../audits")
    ap.add_argument("--no-png", action="store_true")
    ap.add_argument("--trades", default=None, help="trade_history.json: add the turnover/cost ledger")
    ap.add_argument("--brief", action="store_true", help="print aggregates only (entries go to the file)")
    ap.add_argument("--md", default=None, help="also write a markdown summary here (the monthly issue comment)")
    ap.add_argument("--seat-value", default=None, help="seat_value-*.json to add to the --md summary")
    a = ap.parse_args()
    asof = datetime.date.fromisoformat(a.asof).isoformat() if a.asof else datetime.date.today().isoformat()
    if not os.path.exists(a.log):
        raise FileNotFoundError(f"decision log not found: {a.log}")
    rep = build(a.log, asof, a.since)
    if a.trades:
        import trade_stats
        errs = rep["errors"] or []
        rep["ledger"] = safe(lambda: trade_stats.ledger_from_file(a.trades), "trade ledger", errs)
        rep["errors"] = errs or None
    if a.out_dir:
        import json
        os.makedirs(a.out_dir, exist_ok=True)
        jp = os.path.join(a.out_dir, f"scorecard-{asof}.json")
        with open(jp, "w", encoding="utf-8") as fh:
            json.dump(rep, fh, indent=1, default=str)
            fh.write("\n")
        rep["written"] = [os.path.relpath(jp, os.getcwd()).replace(os.sep, "/")]
        if not a.no_png:
            png = safe(lambda: write_png(rep, os.path.join(a.out_dir, f"scorecard-{asof}.png")), "png", [])
            if png:
                rep["written"].append(os.path.relpath(png, os.getcwd()).replace(os.sep, "/"))
    if a.md:
        import json
        seat = None
        if a.seat_value:
            with open(a.seat_value, encoding="utf-8") as fh:
                seat = json.load(fh)
        with open(a.md, "w", encoding="utf-8") as fh:
            fh.write(render_md(rep, seat))
    if a.brief:
        rep = {k: v for k, v in rep.items() if k != "entries"}
    jprint(rep)


if __name__ == "__main__":
    main_guard(main)
