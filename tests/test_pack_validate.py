#!/usr/bin/env python3
"""Pack validator (tools/pack_validate.py) and its run_pack hook. Offline; temp folders only."""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import pack_validate as pv  # noqa: E402
import run_pack  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"  -- {detail}"))
    if not ok:
        FAILURES.append(name)


def pack(quote=None, trends=None, fundamentals=None):
    return {"quote": quote or {}, "financial_trends": trends or {}, "fundamentals": fundamentals or {}}


def run_dir(p):
    tmp = tempfile.mkdtemp()
    rd = os.path.join(tmp, "2026-12-11-TEST")
    os.makedirs(rd)
    if p is not None:
        with open(os.path.join(rd, "data_pack.json"), "w") as fh:
            fh.write(p if isinstance(p, str) else json.dumps(p))
    return tmp, rd


def checks(res):
    return [i["check"].split(":")[0] for i in res["items"]]


def test_ads():
    # the BIDU case: 2.72bn ordinary shares at the ADS price, market cap = price x shares
    q = {"ticker": "BIDU", "price": 63.49, "shares_out": 2722014080.0, "market_cap": 172820673939.2}
    items = pv.check_ads("BIDU", q)
    check("ADS fixture: an 8-share ADS gets a share-basis warning", len(items) == 1 and items[0]["severity"] == "warn"
          and "8x too high" in items[0]["check"], str(items))
    check("ADS: the fix names the ADS-equivalent count", "340,251,760" in items[0]["suggested_fix"], items[0]["suggested_fix"])
    check("ADS: the Hong Kong line is not an ADS", pv.check_ads("9888.HK", q) == [])
    check("ADS: a 1:1 ADR is not flagged", pv.check_ads("TCOM", q) == [])


def test_other_checks():
    gbp = {"price": 6121.0, "shares_out": 1.25e9, "market_cap": 6121.0 * 1.25e9 / 100}
    check("mcap: pence vs pounds named as such", "pence" in pv.check_mcap(gbp)[0]["check"])
    check("mcap: consistent quote passes", pv.check_mcap({"price": 10, "shares_out": 100, "market_cap": 1000}) == [])
    check("mcap: a 30% gap is a warning", pv.check_mcap({"price": 10, "shares_out": 130, "market_cap": 1000})[0]["severity"] == "warn")
    t = pv.check_ttm({"revenue_ttm": 5e9}, {"revenue": [1e9, 0.9e9]})
    check("TTM 5x the fiscal year flagged", t and "ttm_vs_annual" in t[0]["check"])
    check("TTM near the fiscal year passes", pv.check_ttm({"revenue_ttm": 1.1e9}, {"revenue": [1e9]}) == [])
    s = pv.check_series({"fiscal_years": ["2025", "2024"], "revenue": [1.2e12, 1.1e9]})
    check("revenue 1000x jump flagged as a unit shift", s and "decimal_shift" in s[0]["check"], str(s))
    check("a 10x profit swing is not a unit shift", pv.check_series({"net_income": [1e9, 1e8], "revenue": [5e9, 4e9]}) == [])
    check("negative revenue is an error", pv.check_series({"revenue": [-5, 4]})[0]["severity"] == "error")
    check("EBITDA above revenue is an error", pv.check_ebitda_vs_revenue({"ebitda_ttm": 9, "revenue_ttm": 5})[0]["severity"] == "error")
    dz = pv.check_dividend({"dividend_yield_pct": 0.0}, {"dividends_paid": [-175e6, -145e6]})
    check("dividend yield 0 with dividends paid is flagged", dz and "dividend_zero" in dz[0]["check"], str(dz))
    check("a non-payer with yield 0 is not flagged", pv.check_dividend({"dividend_yield_pct": 0.0}, {"dividends_paid": [0, 0]}) == [])
    check("stale fundamentals carried as a warning",
          pv.check_staleness({"stale": True, "banner": "STALE"})[0]["severity"] == "warn")


def test_registry_and_validate():
    kd = pv.known_defects("9888.HK")
    check("registry: the HK line matches the BIDU defect through the entity registry",
          {k["known_defect"] for k in kd} >= {"cny-financials-usd-price"}, str(kd))
    check("registry: an unrelated name has none", pv.known_defects("NVDA") == [])
    reg = json.load(open(os.path.join(ROOT, "config", "data_defects.json")))
    check("registry entries carry id, tickers, field, check, fix, source",
          all(all(d.get(k) for k in ("id", "tickers", "field", "check", "fix", "source")) for d in reg["defects"]))
    tmp, rd = run_dir(pack({"ticker": "BIDU", "price": 63.49, "shares_out": 2722014080.0, "market_cap": 172820673939.2}))
    try:
        res = pv.validate(rd)
        check("validate: the confirmed registry defect is the error, the live check a warning",
              res["counts"]["error"] == 1 and any(i.get("known_defect") == "ads-share-count" and i["severity"] == "error"
                                                  for i in res["items"])
              and any(i["check"].startswith("ads_share_count") and i["severity"] == "warn" for i in res["items"]),
              str(res["counts"]))
        pv.write(rd, res)
        check("quarantine.json written", json.load(open(os.path.join(rd, "quarantine.json")))["ticker"] == "BIDU")
        m = run_pack.run_validator(rd, "BIDU")
        check("run_pack summary carries the counts and the error text", m["counts"]["error"] == 1 and m["errors"])
        check("attention lists quarantine errors",
              "quarantine_errors" in run_pack.attention({"jobs": [], "quarantine": m}))
    finally:
        shutil.rmtree(tmp)
    for content, label in (("{not json", "malformed"), (None, "missing")):
        tmp, rd = run_dir(content)
        try:
            res = pv.validate(rd, "XYZ")
            check(f"validate: {label} data_pack.json is an info item, no raise",
                  res["counts"]["info"] >= 1 and res["counts"]["error"] == 0, str(res))
        finally:
            shutil.rmtree(tmp)


def test_print_and_listing_defects():
    tmp, rd = run_dir(pack({"ticker": "RIO.L", "price": 6121.0, "currency": "GBp", "52w_high": 9117.0, "52w_low": 5442.0}))
    try:
        with open(os.path.join(rd, "prices.csv"), "w") as fh:
            fh.write("Date,Open,High,Low,Close,Volume\n")
            for i in range(252):
                c = 5525.0 + (8306.0 - 5525.0) * (i % 50) / 49
                fh.write(f"2026-01-{i:03d},{c},{c},{c},{c},1\n")
        with open(os.path.join(rd, "valuation_comps.json"), "w") as fh:
            json.dump({"RIO.L": {"ev_ebitda": 5.1}, "BHP": {"ev_ebitda": 6.05}, "GLEN.L": {"ev_ebitda": 6.82},
                       "_summary": {}}, fh)
        res = pv.validate(rd)
        f = {i["field"]: i for i in res["items"]}
        check("52w_print: a quoted high 9.8% above every close is flagged; a low within 8% is not",
              "data_pack.json:quote.52w_high" in f and "data_pack.json:quote.52w_low" not in f, str(sorted(f)))
        check("registry: a London USD reporter's EV/EBITDA is an error",
              f.get("data_pack.json:quote.ev_ebitda", {}).get("severity") == "error", str(sorted(f)))
        check("registry: peers marked in the comps table get the comps defect, by listing",
              "valuation_comps.json:GLEN.L" in f and "valuation_comps.json:RIO.L" in f
              and "valuation_comps.json:BHP" not in f, str(sorted(f)))
    finally:
        shutil.rmtree(tmp)
    check("registry: listing_only keeps a NYSE listing of the same issuer out",
          pv.known_defects("SHEL") == [] and {d["known_defect"] for d in pv.known_defects("SHEL.L")}
          == {"lse-usd-reporter-ev-mix", "lse-usd-reporter-comps-mix",
              "shel-interest-addback-fcff", "shel-fcf-yield-fx-mix"})


def test_labelled_files_are_not_corrected_twice():
    """valuation.py states the basis it converted to; the registry must not then ask a seat to convert by hand."""
    def ids(ticker, files):
        tmp, rd = run_dir(pack({"ticker": ticker, "price": 50.0}))
        try:
            for name, obj in files.items():
                with open(os.path.join(rd, name), "w") as fh:
                    json.dump(obj, fh)
            return {(i["known_defect"], i["field"]) for i in pv.validate(rd)["items"] if i.get("known_defect")}
        finally:
            shutil.rmtree(tmp)

    old = ids("RIO.L", {"valuation_epv.json": {"epv_value_ps": 1}, "valuation_comps.json": {"RIO.L": {}, "GLEN.L": {}}})
    new = ids("RIO.L", {"valuation_epv.json": {"epv_value_ps": 1, "_basis": {"unit": "USD"}},
                        "valuation_comps.json": {"RIO.L": {"basis": "rebuilt in USD"}, "GLEN.L": {}}})
    check("vendor-basis files keep their notes", {("gbp-usd-valuation-mix", "valuation_epv.json"),
          ("lse-usd-reporter-comps-mix", "valuation_comps.json:RIO.L")} <= old, old)
    check("a file or row that states its basis drops them, an unlabelled peer row keeps its own",
          {x for x in new if x[1].startswith("valuation")} == {("lse-usd-reporter-comps-mix", "valuation_comps.json:GLEN.L")}, new)
    check("the data pack's own vendor multiple stays flagged", ("lse-usd-reporter-ev-mix", "data_pack.json:quote.ev_ebitda") in new, new)
    ccj = ids("CCJ", {"valuation_dcf.json": {"fair_value": 1, "_basis": {"unit": "CAD"}}})
    check("CCJ: the converted DCF is clean, the pack's EV/EBITDA is not",
          ("cad-reporter-ev-mix", "data_pack.json:quote.ev_ebitda") in ccj
          and not any(d == "cad-reporter-usd-listing" for d, _ in ccj), ccj)


if __name__ == "__main__":
    test_ads()
    test_other_checks()
    test_registry_and_validate()
    test_print_and_listing_defects()
    test_labelled_files_are_not_corrected_twice()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
