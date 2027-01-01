"""Multi-name comp table for sector / theme scans (promoted from per-run
build_comp_table.py scripts of earlier sector and theme scans).

Prices via common.yf_history (never raw yf.download); fundamentals from
yfinance Ticker.info with per-field fault tolerance -- CN/KR/HK quotes are
expected to be patchy, and gaps are reported, not papered over.

EV/EBITDA recompute: Yahoo's enterpriseToEbitda can be stale, is printed on
negative EBITDA, and for a cross-listing (HKD-quoted CNY reporter, USD ADR of
a CLP reporter) divides a quote-currency cap by reporting-currency statements
(DEC-764 red-team finding). Every row therefore gets `ev_ebitda_calc`,
`ev_sales_calc`, `ps_calc` from the live market cap (converted into the
reporting currency when it differs, with `*_ccy_fixed` aliases). The raw Yahoo
fields are kept for audit.

Usage:
  python3 tools/comp_table.py <universe.json> <outdir> [--fx <portfolio_context.json>]

universe.json: {"universe": {"TICKER": ["Name", "bucket", "CNY"?], ...},
                "benchmarks": {"TICKER": "Name", ...}}        (benchmarks optional)
The optional third element is the reporting currency; set it for cross-listings
because the urllib Yahoo transport does not return `financialCurrency`.
Writes <outdir>/comp_table.json, comp_table.csv, prices.csv (weekly, wide).
"""
import json
import os
import sys

import numpy as np
import pandas as pd

from common import fx_series, jprint, main_guard, quote_currency, realized_vol_ann, yf_history

INFO_FIELDS = [
    "marketCap", "currency", "financialCurrency", "trailingPE", "forwardPE",
    "priceToSalesTrailing12Months", "priceToBook", "enterpriseToEbitda",
    "enterpriseToRevenue", "enterpriseValue", "revenueGrowth", "earningsGrowth",
    "grossMargins", "operatingMargins", "ebitdaMargins", "profitMargins",
    "returnOnEquity", "totalCash", "totalDebt", "totalRevenue", "ebitda",
    "freeCashflow", "operatingCashflow", "beta", "trailingEps", "forwardEps",
    "dividendYield", "shortPercentOfFloat", "recommendationMean",
    "targetMeanPrice", "numberOfAnalystOpinions", "fiftyTwoWeekHigh",
    "fiftyTwoWeekLow", "debtToEquity", "currentRatio",
]


def price_metrics(ticker):
    c = yf_history(ticker, period="2y", interval="1d")["Close"].dropna()
    last = float(c.iloc[-1])

    def mom(n, skip=21):
        if len(c) <= n + skip:
            return None
        return round(float(c.iloc[-1 - skip] / c.iloc[-1 - n - skip] - 1.0) * 100, 1)

    w52 = c.tail(252)
    hi = float(w52.max()) if len(w52) else None
    ytd = c[c.index >= pd.Timestamp(c.index[-1].year, 1, 1, tz=c.index.tz)]
    return {
        "last_close": last,
        "last_date": str(c.index[-1].date()),
        "ret_ytd_pct": None if len(ytd) < 2 else round((last / float(ytd.iloc[0]) - 1.0) * 100, 1),
        "mom_12_1_pct": mom(252),
        "mom_6_1_pct": mom(126),
        "ret_3m_pct": mom(63, skip=0),
        "ret_1m_pct": mom(21, skip=0),
        "vol_ann_63d_pct": round(realized_vol_ann(c.pct_change().dropna(), window=63) * 100, 1),
        "drawdown_from_52w_high_pct": None if not hi else round((last / hi - 1.0) * 100, 1),
        "px_vs_200dma_pct": None if len(c) < 200 else round((last / float(c.tail(200).mean()) - 1.0) * 100, 1),
    }, c


def info_metrics(ticker):
    import yfinance as yf
    info = yf.Ticker(ticker).info or {}
    out = {}
    for f in INFO_FIELDS:
        v = info.get(f)
        if isinstance(v, float) and not np.isfinite(v):
            v = None
        out[f] = v
    return out


def ccy_fix(row, errors, prices=None):
    """Recompute cap-based multiples from the live market cap for every row.

    Yahoo's enterpriseToEbitda can be stale (a cross-listing read 6.4x vs 7.1x
    live on a recent run) and is meaningless on negative EBITDA, so `ev_ebitda_calc` is
    always rebuilt. When quote and reporting currencies differ the cap is first
    converted, and the `*_ccy_fixed` aliases are set. Note Yahoo's marketCap for
    an H/A dual listing is ALL shares at this line's price: the H multiple is
    what an H buyer pays, not the company-level multiple.
    """
    q = row.get("currency") or quote_currency(row["ticker"], prices)
    fin = row.get("financialCurrency") or q
    row["ccy_mismatch"] = q.upper() != fin.upper() if q else None
    row["ebitda_negative"] = row.get("ebitda") is not None and row["ebitda"] <= 0
    if not row.get("marketCap"):
        return
    if q is None:
        errors[f"{row['ticker']}:fx"] = "quote currency missing from price source"
        return
    rate = 1.0
    if row["ccy_mismatch"]:
        try:
            rate = float(fx_series(q, fin, period="1mo").dropna().iloc[-1])
        except Exception as e:
            errors[f"{row['ticker']}:fx"] = f"{type(e).__name__}: {e}"
            return
        row["fx_quote_to_fin"] = rate
    mcap_fin = row["marketCap"] * rate
    ev = mcap_fin + (row.get("totalDebt") or 0) - (row.get("totalCash") or 0)
    calc = {"market_cap_fin_ccy": mcap_fin, "ev_fin_ccy": ev}
    if row.get("ebitda") and row["ebitda"] > 0:
        calc["ev_ebitda_calc"] = round(ev / row["ebitda"], 2)
    if row.get("totalRevenue"):
        calc["ev_sales_calc"] = round(ev / row["totalRevenue"], 2)
        calc["ps_calc"] = round(mcap_fin / row["totalRevenue"], 2)
    row.update(calc)
    if row["ccy_mismatch"]:
        for k in ("ev_ebitda", "ev_sales", "ps"):
            if f"{k}_calc" in calc:
                row[f"{k}_ccy_fixed"] = calc[f"{k}_calc"]


def main():
    args = sys.argv[1:]
    fx_path = None
    if "--fx" in args:
        i = args.index("--fx")
        fx_path = args[i + 1]
        del args[i:i + 2]
    if len(args) < 2:
        raise ValueError("usage: python comp_table.py <universe.json> <outdir> [--fx <portfolio_context.json>]")
    spec = json.load(open(args[0], encoding="utf-8"))
    out_dir = args[1]
    os.makedirs(out_dir, exist_ok=True)

    gbp = {}
    if fx_path:
        try:
            gbp = json.load(open(fx_path, encoding="utf-8")).get("fx_rates_to_gbp", {}) or {}
        except Exception:
            gbp = {}

    rows, frames, errors = [], {}, {}
    for t, entry in spec["universe"].items():
        name, bucket = entry[0], entry[1]
        row = {"ticker": t, "name": name, "bucket": bucket}
        try:
            pm, closes = price_metrics(t)
            row.update(pm)
            frames[t] = closes
        except Exception as e:
            errors[t] = f"prices {type(e).__name__}: {e}"
        try:
            row.update(info_metrics(t))
        except Exception as e:
            errors[f"{t}:info"] = f"{type(e).__name__}: {e}"
        if len(entry) > 2 and entry[2]:
            row["financialCurrency"] = row.get("financialCurrency") or entry[2]
        ccy_fix(row, errors, frames.get(t))
        rate = gbp.get(row.get("currency") or "")
        if row.get("marketCap") and rate:
            row["market_cap_gbp_bn"] = round(row["marketCap"] * rate / 1e9, 2)
        rows.append(row)

    for t in spec.get("benchmarks", {}):
        try:
            frames[t] = yf_history(t, period="2y", interval="1d")["Close"].dropna()
        except Exception as e:
            errors[t] = f"benchmark {type(e).__name__}: {e}"

    with open(os.path.join(out_dir, "comp_table.json"), "w", encoding="utf-8") as f:
        json.dump({"as_of": pd.Timestamp.now().strftime("%Y-%m-%d"), "rows": rows,
                   "benchmarks": spec.get("benchmarks", {}), "errors": errors},
                  f, indent=1, default=str)
    pd.DataFrame(rows).to_csv(os.path.join(out_dir, "comp_table.csv"), index=False)
    if frames:
        px = pd.DataFrame({k: v.tz_localize(None) if v.index.tz is not None else v
                           for k, v in frames.items()})
        px.resample("W-FRI").last().dropna(how="all").to_csv(os.path.join(out_dir, "prices.csv"))
    jprint({"rows": len(rows), "errors": errors, "tickers_ok_prices": sorted(frames)})


if __name__ == "__main__":
    main_guard(main)
