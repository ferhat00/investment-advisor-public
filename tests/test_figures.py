"""Tests for tools/figures.py (labelled amounts) and the basis valuation.py puts a price on. Offline; synthetic companies.

  python tests/test_figures.py
"""
import contextlib
import io
import json
import os
import sys

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import figures as fg  # noqa: E402
import valuation as va  # noqa: E402
import yahoo_urllib as yu  # noqa: E402

FAILS = 0
RATES = {("GBP", "USD"): 1.25, ("USD", "CNY"): 7.0, ("HKD", "CNY"): 0.9}


def check(name, cond, detail=""):
    global FAILS
    print(("ok    " if cond else "FAIL  ") + name + (f"  {str(detail)[:400]}" if detail and not cond else ""))
    FAILS += 0 if cond else 1


def rate(ccy, base, errs=None):
    if (ccy, base) not in RATES and errs is not None:
        errs.append(f"fx {ccy}->{base}: no series")
    return RATES.get((ccy, base))


def info(price, quoted, reports, **kw):
    return {"regularMarketPrice": price, "currency": quoted, "statementCurrency": reports, "sharesOutstanding": 1000.0,
            "ebitda": 5000.0, "totalRevenue": 20000.0, "totalDebt": 3000.0, "totalCash": 1000.0, "freeCashflow": 2000.0, **kw}


def raises(kind, fn):
    try:
        fn()
    except kind as e:
        return str(e)
    return None


def test_amounts():
    usd, cny = fg.Amount(10, "USD"), fg.Amount(70, "CNY")
    check("like amounts add, subtract and divide", ((usd + usd).value, (usd - usd).value, usd / fg.Amount(4, "USD")) == (20, 0, 2.5))
    for op, fn in (("divide", lambda: usd / cny), ("add", lambda: usd + cny), ("subtract", lambda: usd - cny)):
        check(f"two currencies cannot {op}", raises(fg.MixedFigures, fn))
    check("a price per ADS cannot be divided by a value per ordinary share",
          raises(fg.MixedFigures, lambda: fg.Amount(10, "USD", fg.LISTED) / fg.Amount(1, "USD", fg.ORDINARY)))
    check("a bare number cannot join a labelled one", raises(fg.MixedFigures, lambda: usd / 4))


def test_conversions():
    f = fg.from_info("AAA.L", info(800.0, "GBp", "USD"), rate=rate)          # 8 pounds -> 10 dollars
    check("pence and the exchange rate", (f.price_reporting.value, f.market_cap.value, f.ratio("ev", "ebitda")) == (10.0, 10000.0, 2.4), f)
    check("the way back to the quoted price", abs(f.price_reporting.value * f.basis()["to_quoted_price"] - 800) < 1e-3, f.basis())
    check("the printed unit carries the factor back", f.basis()["unit"] == "USD per ordinary share, x80 = GBp quoted", f.basis())
    ads = fg.from_info("BIDU", info(80.0, "USD", "CNY"), rate=rate)           # 8 ordinary shares per ADS: 70 yuan each
    home = fg.from_info("9888.HK", info(70 / 0.9, "HKD", "CNY"), rate=rate)
    check("the ADS ratio comes from the registry", ads.per_unit == 8 and abs(ads.price_reporting.value - 70) < 1e-9, ads)
    check("two listings of one company give one answer", all(
        abs(ads.ratio(a, b) / home.ratio(a, b) - 1) < 1e-9 for a, b in (("ev", "ebitda"), ("market_cap", "totalRevenue"))))
    same = fg.from_info("AAA.DE", info(10.0, "EUR", "EUR"), rate=rate)
    check("one currency needs no conversion", same.same_basis and same.price_scale == 1.0)
    check("a negative EBITDA gives no multiple", fg.from_info("AAA.DE", info(10.0, "EUR", "EUR", ebitda=-5.0), rate=rate).ratio("ev", "ebitda") is None)


def test_refusals():
    cases = {"an unregistered US listing that reports abroad": ("ZZZZ", info(80.0, "USD", "CNY"), "ads_ratio"),
             "no reporting currency": ("AAA.L", info(800.0, "GBp", None), "reporting currency"),
             "no exchange rate": ("AAA.L", info(800.0, "GBp", "NOK"), "exchange rate")}
    for name, (t, i, want) in cases.items():
        f = fg.from_info(t, i, rate=rate)
        msg = raises(fg.Unlabelled, lambda f=f: fg.multiples(f))
        check(f"refused: {name}", msg and want in msg, msg)


def test_transport():
    """The reporting currency is the code on the latest statement values."""
    def pt(date, val, ccy):
        return {"asOfDate": date, "currencyCode": ccy, "reportedValue": {"raw": val}}
    body = {"timeseries": {"result": [{"meta": {"type": ["annualTotalRevenue"]},
                                       "annualTotalRevenue": [pt("2023-12-31", 1.0, "GBP"), None, pt("2025-12-31", 2.0, "USD")]}]}}
    keep = yu._session, yu._get_json
    yu._session, yu._get_json = (lambda: (None, None)), (lambda url: body)
    try:
        rows, ccy = yu._fetch_timeseries("X", ["TotalRevenue"])
    finally:
        yu._session, yu._get_json = keep
    check("statement currency is read from the values", ccy == "USD" and rows["TotalRevenue"][pd.Timestamp("2025-12-31")] == 2.0, (rows, ccy))


def run(*argv):
    keep, out = sys.argv, io.StringIO()
    sys.argv = ["valuation.py", *argv]
    try:
        with contextlib.redirect_stdout(out):
            va.main()
    finally:
        sys.argv = keep
    return json.loads(out.getvalue())


def test_valuation():
    seen, keep = [], (fg.load, va.epv, va._peer_row, va.three_stage)
    env = os.environ.pop("VALUATION_BASIS", None)
    fg.load = lambda t: fg.from_info(t, {"AAA.L": info(800.0, "GBp", "USD"), "BIDU": info(80.0, "USD", "CNY"), "ZZZZ": info(80.0, "USD", "CNY"),
                                         "AAA.DE": info(10.0, "EUR", "EUR")}[t], rate=rate)
    va.epv = lambda t, wacc, scale=1.0: seen.append(scale) or {"ticker": t}
    try:
        plain = run("epv", "AAA.L", "--basis", "vendor")
        lab = run("epv", "AAA.L")
        check("vendor basis is untouched", plain == {"ticker": "AAA.L"} and seen[0] == 1.0, plain)
        check("the default basis works out the scale and states it", seen[1] == 1.25 and lab["_basis"]["reports_in"] == "USD", (seen, lab))
        check("a manual scale is refused on the default basis",
              raises(ValueError, lambda: run("epv", "AAA.L", "--price-scale", "1.3")))
        check("an unknown basis stops the valuation", raises(fg.Unlabelled, lambda: run("epv", "ZZZZ")))
        os.environ["VALUATION_BASIS"] = "vendro"
        check("a mistyped VALUATION_BASIS is refused, not read as vendor", raises(ValueError, lambda: run("epv", "AAA.L")))
        os.environ["VALUATION_BASIS"] = "vendor"
        check("VALUATION_BASIS=vendor still gives the old basis", run("epv", "AAA.L") == {"ticker": "AAA.L"} and seen[-1] == 1.0)
        del os.environ["VALUATION_BASIS"]
        va.three_stage = lambda t, *a, **k: {"ticker": t}
        check("an ADS-equivalent --shares is refused", raises(fg.MixedFigures, lambda: run("three_stage", "BIDU", "--shares", "125")))
        check("an ordinary-share --shares is accepted", run("three_stage", "BIDU", "--shares", "990")["ticker"] == "BIDU")
        va.yf = type("Y", (), {"Ticker": staticmethod(lambda t: type("T", (), {"info": {"enterpriseToEbitda": 9.9, "forwardPE": 12.0}})())})
        rows = {t: va._peer_row(t, True) for t in ("AAA.L", "AAA.DE", "ZZZZ")}
        check("comps: rebuilt, kept as it is, or refused, never mixed", (rows["AAA.L"]["ev_ebitda"], rows["AAA.DE"]["ev_ebitda"],
              rows["ZZZZ"]["ev_ebitda"]) == (2.4, 9.9, None) and rows["ZZZZ"]["basis"].startswith("refused"), rows)
    finally:
        fg.load, va.epv, va._peer_row, va.three_stage = keep
        os.environ.pop("VALUATION_BASIS", None)
        if env is not None:
            os.environ["VALUATION_BASIS"] = env


def main():
    for t in (test_amounts, test_conversions, test_refusals, test_transport, test_valuation):
        t()
    print("all ok" if not FAILS else f"{FAILS} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
