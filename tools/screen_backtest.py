"""Walk-forward backtest of the systematic screen: the price-only composites (INV-2 item 8) and, point-in-time, the fundamental legs (INV-12).

universe_screen.py blends a factor composite and a quality composite. Before the fundamental legs are
trusted, this tool tests the part that CAN be tested honestly: the legs built from prices alone,

  momentum_12_1 : price 21 trading days ago over price 252 days ago, minus 1 (as quant_factors.stock_factors)
  low_vol       : minus the annualised stdev of daily returns over the last 252 days
  price_only    : mean of the two cross-sectional z-scores (winsorised at +/-3, as universe_screen.zscore)

At each month-end t the signal uses only prices up to t. Nothing is fitted, so every month is out of
sample (walk-forward by construction). The signal is ranked against the forward return from t to t+h
months, h in {1, 2, 3, 6}; the monthly rank information coefficient (Spearman) is the score, and its
decay across h says how fast the signal goes stale (the case for or against a monthly cadence).

Fundamental legs (point-in-time, from SEC XBRL companyfacts; tools/pit_legs.py defines the legs):
FCF yield, ROE, revenue growth, GP/A, cash-based OP / assets, ROCE, -leverage, -net issuance and the two
composites the live screen builds from them (quant_factors.zscore_vs_peers, quality_tools.qmj_peers),
plus their 50/50 blend. At each month-end t a leg uses only facts FILED BEFORE t, with the share count
and price known at t. Four cuts, each scored at 1, 2, 3 and 6 months with the same IC statistics and
the same t >= 2 verdict: US 10-K filers over the longest window prices allow; every SEC filer (adds the
UK and EU names that file a 20-F, annual only, converted to the price currency) from April 2018, when
the first 20-F XBRL is in; and both without banks and insurers. Names with no SEC XBRL filings are listed
as untested; a failed fetch is a gaps entry, never a crash.

What this does NOT cover, on purpose:
  - The universe (config/universe.json) is today's list of large caps, so names that fell out of the
    large-cap set are missing: survivorship bias flatters long-only signals, momentum most.
  - IC is cross-sectional and before costs; it is not a return forecast.
  - The 53 UK and EU names with no SEC filing, and any name whose tags are missing in a month.
  - Power: with an IC standard deviation near 0.15, about 108 months detect only a mean IC near 0.03.

Usage:
  python tools/screen_backtest.py run [--universe config/universe.json] [--years 10] [--asof YYYY-MM-DD]
                                      [--out-dir audits] [--limit N] [--no-fundamentals]
  python tools/screen_backtest.py show audits/screen_backtest-<asof>.json

The audit holds IC statistics and the month list only, no prices and no filing values. Data access is injectable
(`fetch_prices`) so tests run offline. Names that cannot be fetched drop out with a `gaps` entry.
"""
import argparse
import datetime
import json
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard, rnd  # noqa: E402
import universe_screen as us  # noqa: E402
import pit_legs  # noqa: E402

ROOT = us.ROOT
HORIZONS = (1, 2, 3, 6)   # months ahead
MOM_LOOKBACK, MOM_SKIP = 252, 21   # trading days: 12-1 momentum
VOL_WINDOW = 252
MIN_NAMES = 10            # per month; a rank IC on fewer names is noise
MIN_MONTHS = 24           # below this no verdict is given
T_BAR = 2.0
SIGNALS = ("momentum_12_1", "low_vol", "price_only")
# A count or average at the wrong scale (millions, one share class) gives a market cap far below any name in
# this large-cap universe; its FCF yield is left blank rather than scored.
MIN_MCAP_USD = 0.5e9
FUND_YEARS = 18           # price history asked for the fundamental test: 2009 filings are the first XBRL
ALL_SEC_FROM = "2018-04-01"   # the 20-F filers' first XBRL annual reports are filed Feb-Jun 2018
FILERS = os.path.join(ROOT, "config", "sec_filers.json")
LEGS = ("fcf_yield", "roe", "rev_growth", "gp_to_assets", "cash_op_to_assets", "roce", "neg_leverage",
        "neg_net_issuance")
FUND_SIGNALS = LEGS + ("factor_composite", "quality_composite", "screen_score")
FACTOR_LEGS = ("fcf_yield", "roe", "rev_growth")
QUALITY_LEGS = ("gp_to_assets", "cash_op_to_assets", "roe", "roce", "neg_leverage", "neg_net_issuance")
QUOTE = {".AS": ("EUR", 1.0), ".PA": ("EUR", 1.0), ".MI": ("EUR", 1.0), ".MC": ("EUR", 1.0),
         ".DE": ("EUR", 1.0), ".BR": ("EUR", 1.0)}
FX_PAIRS = {"GBP": "GBPUSD=X", "EUR": "EURUSD=X"}   # USD per unit


def month_end_positions(index):
    """Row positions of the last trading day of each calendar month in a sorted DatetimeIndex."""
    s = pd.Series(np.arange(len(index)), index=index)
    return [int(v) for v in s.groupby([index.year, index.month]).max().sort_index().values]


def signals_at(px, i):
    """{signal: {ticker: value}} for the price frame row position i, from rows <= i only.
    A name needs a price at i, i-21, i-252 and a full vol window; otherwise it has no signal that month."""
    if i < MOM_LOOKBACK:
        return {s: {} for s in SIGNALS}
    mom = px.iloc[i - MOM_SKIP] / px.iloc[i - MOM_LOOKBACK] - 1
    win = px.iloc[i - VOL_WINDOW:i + 1]
    vol = win.pct_change(fill_method=None).iloc[1:].std() * np.sqrt(252)
    ok = px.iloc[i].notna() & px.iloc[i - MOM_SKIP].notna() & px.iloc[i - MOM_LOOKBACK].notna() \
        & (win.notna().sum() >= VOL_WINDOW)
    mom = {t: float(mom[t]) for t in px.columns[ok] if np.isfinite(mom[t])}
    vol = {t: float(vol[t]) for t in px.columns[ok] if np.isfinite(vol[t])}
    mz, vz = us.zscore(mom), us.zscore({t: -v for t, v in vol.items()})
    both = {t: (mz[t] + vz[t]) / 2 for t in mz if t in vz}
    return {"momentum_12_1": mz, "low_vol": vz, "price_only": both}


def rank_ic(signal, fwd):
    """Spearman rank correlation over the names both dicts hold; (None, n) below MIN_NAMES."""
    names = [t for t in signal if t in fwd and np.isfinite(fwd[t])]
    if len(names) < MIN_NAMES:
        return None, len(names)
    a = pd.Series([signal[t] for t in names]).rank().to_numpy()
    b = pd.Series([fwd[t] for t in names]).rank().to_numpy()
    if a.std() == 0 or b.std() == 0:
        return None, len(names)
    return float(np.corrcoef(a, b)[0, 1]), len(names)


def quintile_spread(signal, fwd):
    """Mean forward return of the top fifth by signal minus the bottom fifth (equal weight); None if too few."""
    names = sorted((t for t in signal if t in fwd and np.isfinite(fwd[t])), key=lambda t: signal[t])
    if len(names) < MIN_NAMES:
        return None
    k = max(1, len(names) // 5)
    return float(np.mean([fwd[t] for t in names[-k:]]) - np.mean([fwd[t] for t in names[:k]]))


def ic_stats(ics, horizon):
    """Summary of a month-ordered list of ICs. The t-stat uses every horizon-th month only: forward
    windows of h months overlap, and overlapping samples overstate significance by about sqrt(h)."""
    v = np.array([x for x in ics if x is not None], dtype=float)
    out = {"n_months": int(len(v)), "mean_ic": None, "median_ic": None, "sd_ic": None, "ic_ir": None,
           "hit_rate": None, "t_stat_nonoverlap": None, "n_nonoverlap": None,
           "mean_ic_first_half": None, "mean_ic_second_half": None}
    if len(v) == 0:
        return out
    out.update(mean_ic=rnd(v.mean(), 4), median_ic=rnd(float(np.median(v)), 4), hit_rate=rnd(float((v > 0).mean()), 3))
    if len(v) >= 2:
        sd = float(v.std(ddof=1))
        out["sd_ic"] = rnd(sd, 4)
        out["ic_ir"] = rnd(v.mean() / sd, 3) if sd else None
        half = len(v) // 2
        out["mean_ic_first_half"], out["mean_ic_second_half"] = rnd(v[:half].mean(), 4), rnd(v[half:].mean(), 4)
    s = v[::max(1, int(horizon))]
    out["n_nonoverlap"] = int(len(s))
    if len(s) >= 3 and s.std(ddof=1) > 0:
        out["t_stat_nonoverlap"] = rnd(float(s.mean() / (s.std(ddof=1) / np.sqrt(len(s)))), 2)
    return out


def verdict(stats):
    """Plain reading of the 1-month price_only stats: the bar a fundamental leg is held to first."""
    n, t, m = stats.get("n_months") or 0, stats.get("t_stat_nonoverlap"), stats.get("mean_ic")
    if n < MIN_MONTHS or t is None or m is None:
        return f"no verdict: fewer than {MIN_MONTHS} monthly observations"
    if m > 0 and t >= T_BAR:
        return f"supported: mean IC {m:+.3f}, t {t:.2f} >= {T_BAR}"
    if m < 0 and t <= -T_BAR:
        return f"inverted: mean IC {m:+.3f}, t {t:.2f}; the composite ranks the wrong way"
    return f"not supported: mean IC {m:+.3f}, t {t:.2f} inside +/-{T_BAR}; no evidence the ranking predicts"


def backtest(px, horizons=HORIZONS):
    """Pure core. px: DataFrame of daily adjusted closes (DatetimeIndex, one column per ticker)."""
    # US, UK and euro-area sessions differ by holiday; carry a close over a short gap (<= 5 days) so a
    # local holiday does not count as missing history and silently drop that name from the month.
    px = px.sort_index().ffill(limit=5)
    me = month_end_positions(px.index)
    per_month, series = [], {(s, h): [] for s in SIGNALS for h in horizons}
    spread = []
    for k, i in enumerate(me):
        sig = signals_at(px, i)
        row = {"month_end": str(px.index[i].date()), "n_signal": len(sig["price_only"]), "ic": {}}
        for h in horizons:
            if k + h >= len(me):
                for s in SIGNALS:
                    series[(s, h)].append(None)
                continue
            fwd = (px.iloc[me[k + h]] / px.iloc[i] - 1).dropna().to_dict()
            for s in SIGNALS:
                ic, _ = rank_ic(sig[s], fwd)
                series[(s, h)].append(ic)
                if ic is not None:
                    row["ic"][f"{s}@{h}m"] = rnd(ic, 4)
            if h == 1:
                sp = quintile_spread(sig["price_only"], fwd)
                if sp is not None:
                    spread.append(sp)
        if row["ic"]:
            per_month.append(row)
    stats = {s: {f"{h}m": ic_stats(series[(s, h)], h) for h in horizons} for s in SIGNALS}
    po1 = stats["price_only"]["1m"]
    return {"months_scored": len(per_month),
            "first_month": per_month[0]["month_end"] if per_month else None,
            "last_month": per_month[-1]["month_end"] if per_month else None,
            "stats": stats,
            "top_minus_bottom_quintile_1m": {"mean": rnd(float(np.mean(spread)), 4) if spread else None,
                                             "n_months": len(spread)},
            "verdict": verdict(po1), "by_month": per_month}


# ------------------------------------------------------------------ fundamental legs, point-in-time
def load_filers(path=FILERS):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)["filers"]


def _price_currency(ticker, prices):
    """Currency and divisor for market cap, using the London price source's own quote units."""
    from common import quote_units, venue_suffix
    if venue_suffix(ticker) == "L":
        units = quote_units(ticker, prices)
        return ("GBP", 100.0) if units == "GBp" else (units, 1.0)
    for suffix, q in QUOTE.items():
        if ticker.upper().endswith(suffix):
            return q
    return "USD", 1.0


def cuts_for(filers):
    """{cut name: (predicate on a ticker, first month-end date as ISO or None)}."""
    us10k = lambda t: filers[t]["form"] == "10-K"  # noqa: E731
    nonfin = lambda t: not filers[t]["financial"]  # noqa: E731
    return {"us_10k": (us10k, None),
            "all_sec": (lambda t: True, ALL_SEC_FROM),
            "us_10k_ex_financials": (lambda t: us10k(t) and nonfin(t), None),
            "all_sec_ex_financials": (nonfin, ALL_SEC_FROM)}


def _at(series, ts):
    """Last value of a date-indexed series on or before ts, or None."""
    if series is None or len(series) == 0:
        return None
    v = series.asof(ts)
    return float(v) if pd.notna(v) else None


def split_factor(raw, start, end):
    """Product of the events in Yahoo's split table dated after ordinal `start` and, when `end` is given, up to and
    including it. Spin-offs are in the table too: they move the price series, so the market cap needs them;
    net issuance applies a factor only when the two counts show it (pit_legs.fundamentals_at)."""
    if raw is None:
        return 1.0
    sp = raw["Stock Splits"]
    sp = sp[(sp > 0) & (sp.index > pd.Timestamp(datetime.date.fromordinal(start)))]
    if end is not None:
        sp = sp[sp.index <= pd.Timestamp(datetime.date.fromordinal(end))]
    return float(np.prod(list(sp))) if len(sp) else 1.0


def fcf_yield(fcf, shares, raw, fx, ticker, ts):
    """(operating cash flow - capex) / market cap, both in the price currency. fcf: (value, unit); shares: (count,
    end ordinal). Market cap = shares x unadjusted price at ts. `raw` holds the split-adjusted (not dividend-
    adjusted) close and the split events: a count taken on a past date is restated to today's split basis
    (times every split after that date) because the price series is on today's basis. Needs a price at ts
    and, when the reporting currency differs from the quote currency, an exchange rate at ts."""
    if not fcf or not shares or raw is None:
        return None
    price = _at(raw["Close"], ts)
    if not price:
        return None
    mcap = shares[0] * split_factor(raw, shares[2], None) * price
    ccy, div = _price_currency(ticker, raw)
    if ccy is None:
        return None
    mcap /= div

    def usd_per(c):
        return 1.0 if c == "USD" else _at((fx or {}).get(c), ts)
    num, den = usd_per(fcf[1]), usd_per(ccy)
    if not num or not den or mcap * den < MIN_MCAP_USD:
        return None
    return fcf[0] * num / den / mcap


def _price_features(px, i):
    """{ticker: (momentum_12_1_pct, vol_ann_pct)} for names with the full window at row i (as signals_at)."""
    if i < MOM_LOOKBACK:
        return {}
    mom = px.iloc[i - MOM_SKIP] / px.iloc[i - MOM_LOOKBACK] - 1
    win = px.iloc[i - VOL_WINDOW:i + 1]
    vol = win.pct_change(fill_method=None).iloc[1:].std() * np.sqrt(252)
    ok = px.iloc[i].notna() & px.iloc[i - MOM_SKIP].notna() & px.iloc[i - MOM_LOOKBACK].notna() \
        & (win.notna().sum() >= VOL_WINDOW)
    return {t: (100 * float(mom[t]), 100 * float(vol[t])) for t in px.columns[ok]
            if np.isfinite(mom[t]) and np.isfinite(vol[t])}


def month_legs(px, i, facts, raw, fx):
    """{ticker: {leg: value}} at row i, each from facts filed before that date and the price then."""
    ts = px.index[i]
    t_ord = ts.date().toordinal()
    feats = _price_features(px, i)
    out = {}
    for t, (mom, vol) in feats.items():
        f = facts.get(t)
        if not f:
            continue
        fund = pit_legs.fundamentals_at(f, t_ord, lambda a, b, r=raw.get(t): split_factor(r, a, b))
        legs = {k: fund[k] for k in LEGS if k != "fcf_yield" and fund.get(k) is not None}
        y = fcf_yield(fund["fcf"], fund["shares"], raw.get(t), fx, t, ts)
        if y is not None:
            legs["fcf_yield"] = y
        legs["_mom_pct"], legs["_vol_pct"] = mom, vol
        out[t] = legs
    return out


def composites(legs):
    """The live screen's own composites over {ticker: legs}: factor via quant_factors.zscore_vs_peers, quality via
    quality_tools.qmj_peers (through universe_screen), each re-standardised and blended 50/50 as the screen does.
    A name joins a composite only when it has at least one fundamental leg for it. As in quant_factors.stock_factors
    a missing ROE or revenue growth is scored 0% (well below the typical value); a missing FCF yield is left out
    and counts as a neutral z of 0 inside zscore_vs_peers."""
    fdata = {t: {"momentum_12_1_pct": d["_mom_pct"], "vol_ann_pct": d["_vol_pct"],
                 "quality__roe_pct": 100 * d.get("roe", 0.0), "growth__rev_pct": 100 * d.get("rev_growth", 0.0),
                 **({"value__fcf_yield_pct": 100 * d["fcf_yield"]} if "fcf_yield" in d else {})}
             for t, d in legs.items() if any(k in d for k in FACTOR_LEGS)}
    qdata = {t: {"ticker": t, **{k: d[k] for k in QUALITY_LEGS if k in d}}
             for t, d in legs.items() if any(k in d for k in QUALITY_LEGS)}
    fcomp, qcomp = us.factor_composites(fdata), us.quality_composites(qdata)
    fcomp = {t: v for t, v in fcomp.items() if v is not None}
    qcomp = {t: v for t, v in qcomp.items() if v is not None}
    fz, qz = us.zscore(fcomp), us.zscore(qcomp)
    both = {t: us.blend(fz[t], qz[t]) for t in fz if t in qz}
    return {"factor_composite": fz, "quality_composite": qz, "screen_score": both}


def fundamental_backtest(px, filers, facts, raw, fx, horizons=HORIZONS):
    """Pure core. px: daily adjusted closes; filers: config/sec_filers.json's `filers`; facts: {ticker: pit_legs.Facts};
    raw: {ticker: DataFrame[Close, Stock Splits]}; fx: {currency: USD-per-unit close series}. One walk-forward
    pass over the month-ends; each cut scores its own names (composites are standardised within the cut)."""
    px = px.sort_index().ffill(limit=5)
    me = month_end_positions(px.index)
    cuts = cuts_for(filers)
    series = {(c, s, h): [] for c in cuts for s in FUND_SIGNALS for h in horizons}
    months = {c: [] for c in cuts}
    for k, i in enumerate(me):
        ts = px.index[i]
        legs = month_legs(px, i, facts, raw, fx)
        for cut, (member, start) in cuts.items():
            if start and ts < pd.Timestamp(start):
                continue
            sub = {t: d for t, d in legs.items() if member(t)}
            sig = {leg: {t: d[leg] for t, d in sub.items() if leg in d} for leg in LEGS}
            sig.update(composites(sub))
            row = {"month_end": str(ts.date()), "n": {s: len(sig[s]) for s in FUND_SIGNALS}, "ic": {}}
            for h in horizons:
                if k + h >= len(me):
                    for s in FUND_SIGNALS:
                        series[(cut, s, h)].append(None)
                    continue
                fwd = (px.iloc[me[k + h]] / px.iloc[i] - 1).dropna().to_dict()
                for s in FUND_SIGNALS:
                    ic, _ = rank_ic(sig[s], fwd)
                    series[(cut, s, h)].append(ic)
                    if ic is not None:
                        row["ic"][f"{s}@{h}m"] = rnd(ic, 4)
            if row["ic"]:
                months[cut].append(row)
    out = {}
    for cut in cuts:
        stats = {s: {f"{h}m": ic_stats(series[(cut, s, h)], h) for h in horizons} for s in FUND_SIGNALS}
        by = months[cut]
        out[cut] = {"months_scored": len(by), "first_month": by[0]["month_end"] if by else None,
                    "last_month": by[-1]["month_end"] if by else None,
                    "names_in_cut": sum(1 for t in filers if cuts[cut][0](t)),
                    "mean_names_per_month": {s: rnd(float(np.mean([m["n"][s] for m in by])), 1) if by else None
                                             for s in FUND_SIGNALS},
                    "stats": stats,
                    "verdicts": {s: {h: verdict(st) for h, st in by_h.items()} for s, by_h in stats.items()},
                    "detectable_mean_ic": {s: detectable_ic(by_h["1m"]) for s, by_h in stats.items()},
                    "by_month": by}
    return out


def detectable_ic(st):
    """Mean IC the t >= T_BAR bar can see at this sample's spread: T_BAR x sd / sqrt(non-overlapping months)."""
    sd, n = st.get("sd_ic"), st.get("n_nonoverlap")
    return rnd(T_BAR * sd / np.sqrt(n), 3) if sd and n else None


def fetch_facts_default(ciks):
    """Reported values of one filer (current CIK plus predecessors), through edgar_filings' paced, cached
    fetch. A failure on any CIK raises: the caller turns it into a gaps entry."""
    import edgar_filings as ef
    import filing_facts
    from common import _retry
    rows = []
    for c in ciks:
        url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{int(c):010d}.json"
        cf = _retry(lambda u=url: ef._edgar_get(u, ttl=6 * 3600))
        rows.extend(filing_facts.extract_history(cf))
    return rows


def fetch_raw_default(ticker, years):
    """Split-adjusted, not dividend-adjusted closes and split events (tz-naive dates)."""
    import yfinance as yf
    from common import _cached, _retry

    def _fetch():
        return _retry(_download, no_retry=(ValueError,))

    def _download():
        df = yf.Ticker(ticker).history(period=f"{int(years)}y", auto_adjust=False, actions=True)
        if df is None or df.empty:
            raise ValueError("no price history")
        if getattr(df.index, "tz", None) is not None:
            df.index = df.index.tz_localize(None)
        return df[["Close", "Stock Splits"]]
    return _cached("sb_raw", f"{ticker}|{years}|quote-units", _fetch)


def fetch_fx_default(pair, years):
    from common import yf_history
    return yf_history(pair, period=f"{int(years)}y")["Close"]


def build_fundamental(universe, px, years, fetch_facts=None, fetch_raw=None, fetch_fx=None, filers=None, gaps=None):
    """Fetch facts, raw prices and rates for the mapped names and run the point-in-time backtest."""
    gaps = [] if gaps is None else gaps
    filers = load_filers() if filers is None else filers
    ff, fr, fx_fetch = fetch_facts or fetch_facts_default, fetch_raw or fetch_raw_default, fetch_fx or fetch_fx_default
    mapped = {t: f for t, f in filers.items() if t in universe}
    untested = [t for t in universe if t not in filers]
    facts, raw = {}, {}
    for t, f in mapped.items():
        if t not in px.columns:
            gaps.append(f"{t}: fundamentals not tested, no prices")
            continue
        try:
            facts[t] = pit_legs.Facts(ff(f["ciks"]), f.get("share_basis"))
        except Exception as e:
            gaps.append(f"{t}: SEC companyfacts failed ({type(e).__name__}: {e})")
            continue
        if not facts[t]:
            gaps.append(f"{t}: SEC companyfacts held none of the tags the legs read")
            del facts[t]
            continue
        try:
            raw[t] = fr(t, years)
        except Exception as e:
            gaps.append(f"{t}: unadjusted prices failed ({type(e).__name__}: {e})")
            del facts[t]
    fx = {}
    need = FX_PAIRS if facts else {}
    for c in sorted(need):
        try:
            fx[c] = fx_fetch(FX_PAIRS[c], years)
        except Exception as e:
            gaps.append(f"{c}: exchange rate failed ({type(e).__name__}: {e}); FCF yield blank for names that need it")
    used = {t: f for t, f in mapped.items() if t in facts}
    cuts = fundamental_backtest(px[[t for t in px.columns if t in facts]], used, facts, raw, fx) \
        if len(facts) >= MIN_NAMES else {}
    today = datetime.date.today().toordinal()
    no_count = sorted(t for t, f in facts.items() if f.shares(today) is None)
    return {"cuts": cuts, "n_mapped": len(mapped), "n_tested": len(facts), "untested": untested,
            "no_usable_share_count_today": no_count,
            "legs": list(LEGS), "composites": ["factor_composite", "quality_composite", "screen_score"],
            "years_requested": int(years), "source": "SEC XBRL companyfacts, values filed before each month-end",
            "definitions": {"fcf_yield": "(operating cash flow - capex) / (shares known x price at t)",
                            "roe": "net income / equity", "rev_growth": "revenue growth, like-for-like period",
                            "gp_to_assets": "gross profit / total assets",
                            "cash_op_to_assets": "(GP - SG&A - d receivables - d inventory + d payables) / assets",
                            "roce": "EBIT / (total assets - current liabilities)",
                            "neg_leverage": "-(debt / total assets)", "neg_net_issuance": "-(shares / shares a year ago - 1)"},
            "flows": "latest annual, or last four quarters where 10-Q filings exist; 20-F annual only",
            "biases": ["survivorship: today's names only", "UK and EU names with no SEC filing are untested",
                       "20-F names start in 2018 and report once a year, so their figures are up to a year old"]}


def fetch_prices_default(ticker, years):
    from common import yf_history
    return yf_history(ticker, period=f"{int(years)}y")["Close"]


def build(universe, years=10, asof=None, fetch_prices=None, gaps=None, fundamentals=None):
    """fundamentals: None skips the point-in-time fundamental test; a dict (possibly empty) runs it, its keys
    fetch_facts / fetch_raw / fetch_fx / filers replacing the network readers and the SEC filer map."""
    gaps = [] if gaps is None else gaps
    fp = fetch_prices or fetch_prices_default
    fetch_years = max(int(years), FUND_YEARS) if fundamentals is not None else int(years)
    cols = {}
    for t in universe:
        try:
            s = fp(t, fetch_years)
            if s is None or len(s.dropna()) < MOM_LOOKBACK + 24:
                gaps.append(f"{t}: price history too short")
                continue
            cols[t] = s
        except Exception as e:
            gaps.append(f"{t}: prices failed ({type(e).__name__}: {e})")
    full = pd.DataFrame(cols)
    # The price-only legs keep the window they always had (the last `years` years), so adding the longer
    # fundamental window cannot move their statistics.
    px = full if fetch_years == int(years) or full.empty else \
        full[full.index >= full.index.max() - pd.DateOffset(years=int(years))]
    res = backtest(px) if len(px.columns) >= MIN_NAMES else {"months_scored": 0, "stats": {}, "by_month": [],
                                                              "verdict": "no verdict: too few names fetched"}
    n_uni = len(universe)
    out = {"asof": str(asof or datetime.date.today().isoformat())[:10], "universe_size": n_uni,
           "n_with_prices": len(cols), "years_requested": int(years), "horizons_months": list(HORIZONS),
           "signals": {"momentum_12_1": "price(t-21d)/price(t-252d)-1", "low_vol": "-annualised stdev, 252d",
                       "price_only": "mean of the two z-scores, winsorised +/-3"},
           "walk_forward": "signal at each month-end uses prices up to that day only; nothing is fitted",
           "biases": ["survivorship: universe is today's large caps", "gross of costs"],
           **res}
    if fundamentals is None:
        out["not_tested"] = ["factor composite fundamental legs (FCF yield, ROE, revenue growth)",
                             "quality composite (GP/A, cash OP, ROE, ROCE, leverage, issuance)",
                             "reason: yfinance statements are not point-in-time; the SEC-filing test runs unless --no-fundamentals is given"]
    elif full.empty:
        out["fundamental"] = {"cuts": {}, "untested": list(universe), "n_tested": 0}
    else:
        out["fundamental"] = build_fundamental(universe, full, fetch_years, gaps=gaps, **fundamentals)
    out["gaps"] = gaps
    return out


def write_audit(res, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"screen_backtest-{res['asof']}.json")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(res, fh, indent=1)
        fh.write("\n")
    return path


def render(res):
    lines = [f"Screen backtest {res['asof']}: {res.get('months_scored', 0)} months "
             f"({res.get('first_month')} to {res.get('last_month')}), "
             f"{res['n_with_prices']}/{res['universe_size']} names with prices",
             f"Verdict (price_only, 1m): {res['verdict']}", "", "Mean rank IC by horizon (t on non-overlapping months):"]
    for s, by_h in (res.get("stats") or {}).items():
        cells = []
        for h, st in by_h.items():
            cells.append(f"{h} {st['mean_ic'] if st['mean_ic'] is not None else 'n/a'}"
                         f" (t {st['t_stat_nonoverlap'] if st['t_stat_nonoverlap'] is not None else 'n/a'})")
        lines.append(f"  {s:<14s} " + "  ".join(cells))
    fund = res.get("fundamental")
    if fund:
        lines += _render_fundamental(fund)
    elif "not_tested" in res:
        lines.append("Not tested: the fundamental legs (run without --no-fundamentals for the point-in-time test).")
    lines.append(f"Gaps: {len(res['gaps'])}.")
    return "\n".join(lines)


def _render_fundamental(fund):
    lines = ["", f"Fundamental legs, point-in-time from SEC filings: {fund.get('n_tested', 0)} names tested, "
                 f"{len(fund.get('untested') or [])} untested (no SEC XBRL filings)."]
    if fund.get("no_usable_share_count_today"):
        lines.append("No usable share count (FCF yield blank, net issuance 0): "
                     + ", ".join(fund["no_usable_share_count_today"]))
    for cut, c in (fund.get("cuts") or {}).items():
        lines += ["", f"[{cut}] {c['months_scored']} months ({c['first_month']} to {c['last_month']}), "
                      f"{c['names_in_cut']} names in the cut. Mean rank IC (t, non-overlapping) by horizon; "
                      "verdict is the 1m reading, * marks a horizon that reaches |t| >= 2:"]
        for sig, by_h in c["stats"].items():
            cells = [f"{h} {st['mean_ic'] if st['mean_ic'] is not None else 'n/a'}"
                     f" (t {st['t_stat_nonoverlap'] if st['t_stat_nonoverlap'] is not None else 'n/a'})"
                     + ("*" if c["verdicts"][sig][h].startswith(("supported", "inverted")) else "")
                     for h, st in by_h.items()]
            lines.append(f"  {sig:<18s} " + "  ".join(cells) + f"  | {c['verdicts'][sig]['1m'].split(':')[0]}")
        det = c["detectable_mean_ic"].get("screen_score")
        lines.append(f"  A mean IC below about {det if det is not None else 'n/a'} (1m, screen_score) cannot reach t >= {T_BAR}.")
    return lines


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="backtest and write audits/screen_backtest-<asof>.json")
    r.add_argument("--universe", default=us.DEFAULT_UNIVERSE)
    r.add_argument("--years", type=int, default=10)
    r.add_argument("--asof", default=None)
    r.add_argument("--out-dir", default=os.path.join(ROOT, "audits"))
    r.add_argument("--limit", type=int, default=None)
    r.add_argument("--no-fundamentals", action="store_true", help="price-only legs only (no SEC fetches)")
    s = sub.add_parser("show", help="print a saved backtest")
    s.add_argument("audit")
    a = ap.parse_args()
    if a.cmd == "show":
        with open(a.audit, encoding="utf-8") as fh:
            print(render(json.load(fh)))
        return
    uni, gaps = us.load_universe(a.universe)
    if a.limit:
        uni = dict(list(uni.items())[:a.limit])
    res = build(uni, years=a.years, asof=a.asof, gaps=list(gaps), fundamentals=None if a.no_fundamentals else {})
    path = write_audit(res, a.out_dir)
    try:
        path = os.path.relpath(path, ROOT)
    except ValueError:
        pass
    print(render(res))
    jprint({"audit_file": path.replace(os.sep, "/")})


if __name__ == "__main__":
    main_guard(main)
