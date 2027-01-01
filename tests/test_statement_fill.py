"""Tests for the Total Revenue and EBITDA fills in tools/yahoo_urllib.py. Offline; a made-up company and made-up Yahoo responses.

  python tests/test_statement_fill.py
"""
import os
import sys
import tempfile
import urllib.parse

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import common  # noqa: E402
import credit_tools as ct  # noqa: E402
import market_data as md  # noqa: E402
import valuation as va  # noqa: E402
import yahoo_urllib as yu  # noqa: E402

FAILS = 0
YEARS = ["2025-12-31", "2024-12-31", "2023-12-31", "2022-12-31"]
SERIES = {"TotalRevenue": [], "OperatingRevenue": [900, 800, 700, 600], "CostOfRevenue": [600, 540, 500, 450],
          "GrossProfit": [400, 340, 250, 200], "OperatingIncome": [200, 150, 100, 60], "EBIT": [200, 150, 100, 60],
          "EBITDA": [], "ReconciledDepreciation": [50, 45, 40, 35], "NormalizedEBITDA": [400, 300, 200, 100],
          "NetIncome": [150, 110, 70, 40], "InterestExpense": [10] * 4, "FreeCashFlow": [120, 90, 50, 30],
          "TotalAssets": [2000] * 4, "TotalLiabilitiesNetMinorityInterest": [800] * 4, "WorkingCapital": [300] * 4,
          "RetainedEarnings": [500] * 4, "OrdinarySharesNumber": [100] * 4}
SUM = [1000, 880, 750, 650]        # Gross Profit + Cost Of Revenue


def check(name, cond, detail=""):
    global FAILS
    print(("ok    " if cond else "FAIL  ") + name + (f"  {str(detail)[:400]}" if str(detail) and not cond else ""))
    FAILS += 0 if cond else 1


def yahoo(series):
    """A stand-in for _get_json: serves `series` from the timeseries endpoint and a price from the chart endpoint."""
    def get(url):
        if "/v8/finance/chart/" in url:
            return {"chart": {"result": [{"meta": {"regularMarketPrice": 30.0, "currency": "USD"}}]}}
        types = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["type"][0].split(",")
        return {"timeseries": {"result": [
            {"meta": {"type": [t]}, t: [None if v is None else {"asOfDate": d, "currencyCode": "USD", "reportedValue": {"raw": v}}
                                        for d, v in zip(YEARS, series.get(t.removeprefix("annual"), []))]} for t in types]}}
    return get


def serve(**changes):
    yu._get_json = yahoo({**SERIES, **changes})


def income(**changes):
    serve(**changes)
    return yu.get_statements("X")[0]


def test_tools():
    """An empty annualTotalRevenue: every caller that asks only for Total Revenue gets a series, and the pack says so."""
    serve()
    ft = md.financial_trends("X")
    m = md._margins_from_trends(ft)
    check("financial_trends.revenue is filled", ft["revenue"] == SUM, ft)
    check("the pack names the lines used", "Gross Profit + Cost Of Revenue for 2025-12-31" in ft.get("revenue_note", ""), ft)
    check("margins are filled", m["gross_margin_pct"][0] == 40.0 and m["operating_margin_pct"][0] == 20.0
          and m["fcf_margin_pct"][0] == 12.0 and m["revenue_growth_pct"] == 13.6, m)
    z = 1.2 * 300 / 2000 + 1.4 * 500 / 2000 + 3.3 * 200 / 2000 + 0.6 * 3000 / 800 + 1000 / 2000
    c = ct.credit_profile("X")
    check("the Altman Z and its zone are filled", c["altman_z"] == round(z, 2) and c.get("altman_zone"), c)
    check("the credit file carries the note", "Gross Profit" in c.get("altman_revenue_note", ""), c)
    check("the growth volatility is measured, not the default", va._hist_growth_sd("X", default=9.9) != 9.9)
    check("the quote snapshot uses the same revenue", yu.get_info("X")["totalRevenue"] == 1000)


def test_precedence():
    inc = income(TotalRevenue=[1111, 1010, 909, 808])
    check("a real Total Revenue wins", inc.loc["Total Revenue"].tolist() == [1111, 1010, 909, 808], inc.loc["Total Revenue"].tolist())
    check("nothing filled, nothing noted", "total_revenue_filled" not in inc.attrs and yu.revenue_note(inc) is None, inc.attrs)
    serve(TotalRevenue=[1111, 1010, 909, 808])
    check("no note in the pack either", "revenue_note" not in md.financial_trends("X"))
    inc = income(TotalRevenue=[None, 1010, 909, 808])
    check("only the missing year is filled", inc.loc["Total Revenue"].tolist() == [1000, 1010, 909, 808]
          and list(inc.attrs["total_revenue_filled"]) == [pd.Timestamp(YEARS[0])], (inc.loc["Total Revenue"], inc.attrs))
    inc = income(CostOfRevenue=[], GrossProfit=[])
    check("without gross profit, Operating Revenue is used and called approximate",
          inc.loc["Total Revenue"].tolist() == SERIES["OperatingRevenue"] and "APPROXIMATE" in yu.revenue_note(inc), yu.revenue_note(inc))
    inc = income(CostOfRevenue=[], GrossProfit=[], OperatingRevenue=[])
    check("with no source there is no row", "Total Revenue" not in inc.index and yu.revenue_note(inc) is None)


def test_ebitda():
    serve()
    c, q, inc = ct.credit_profile("X"), md.quote("X"), yu.get_statements("X")[0]
    check("EBITDA is EBIT + depreciation, not the normalized line", inc.loc["EBITDA"].tolist() == [250, 195, 140, 95], inc)
    check("the credit file and the quote use it and say so", c["ebitda_ttm"] == q["ebitda_ttm"] == 250
          and "EBIT + Reconciled Depreciation" in c.get("ebitda_note", "") and q.get("ebitda_note") == c.get("ebitda_note"), (c, q))
    inc = income(EBITDA=[None, 194, 139, 94])
    check("a real EBITDA wins; only the missing year is filled", inc.loc["EBITDA"].tolist() == [250, 194, 139, 94]
          and list(inc.attrs["ebitda_filled"]) == [pd.Timestamp(YEARS[0])], (inc.loc["EBITDA"], inc.attrs))
    serve(EBITDA=[251, 194, 139, 94])
    check("a real latest EBITDA carries no note", "ebitda_note" not in ct.credit_profile("X") and md.quote("X")["ebitda_ttm"] == 251)
    inc = income(NormalizedEBITDA=[])
    check("no EBITDA is made up where Yahoo has no normalized one (insurers)", "EBITDA" not in inc.index and yu.ebitda_note(inc) is None)
    serve(ReconciledDepreciation=[])
    c = ct.credit_profile("X")
    check("a fallback to Normalized EBITDA is stated", c["ebitda_ttm"] == 400 and "Normalized EBITDA" in c.get("ebitda_note", ""), c)


def test_cache():
    """A frame cached under the old key, without the row, is not served; the note survives the cache."""
    os.environ["IC_CACHE_TTL"] = "3600"
    old = pd.DataFrame({pd.Timestamp(YEARS[0]): {"Operating Revenue": 900}})
    for key in ("X|ccy1", "X|ccy1-rev1"):
        common._cached("ystmt", key, lambda: (old, old, old))
    serve()
    yu.get_statements("X")
    yu._get_json = lambda url: {}
    inc = yu.get_statements("X")[0]
    check("the old cache entry is not served", {"Total Revenue", "EBITDA"} <= set(inc.index), inc)
    check("the note survives the cache", "Gross Profit" in (yu.revenue_note(inc) or ""), inc.attrs)


def main():
    keep = yu._session, yu._get_json, ct._risk_free
    env = {k: os.environ.get(k) for k in ("IC_CACHE_DIR", "IC_CACHE_TTL")}
    yu._session, ct._risk_free = (lambda: (None, None)), (lambda tenor: (0.04, "test"))
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.update(IC_CACHE_DIR=tmp, IC_CACHE_TTL="0")
            for t in (test_tools, test_precedence, test_ebitda, test_cache):
                t()
    finally:
        yu._session, yu._get_json, ct._risk_free = keep
        for k, v in env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    print("all ok" if not FAILS else f"{FAILS} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
