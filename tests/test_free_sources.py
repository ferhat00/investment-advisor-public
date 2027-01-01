"""Offline tests for the keyless data sources (FCA, BoE, ONS, ECB, EIA, Companies House, GDELT),
their wiring (macro uk_europe, commodity inventory, crowding .L shorts), the short-interest
null fix and the TLS CA-bundle guard. Every fetch is injected; nothing touches the network."""
import json
import os
import sys
import urllib.error
from types import SimpleNamespace

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))

import boe_data  # noqa: E402
import common  # noqa: E402
import companies_house  # noqa: E402
import ecb_data  # noqa: E402
import eia_data  # noqa: E402
import fca_shorts  # noqa: E402
import gdelt_news  # noqa: E402
import ons_data  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    print(f"{'ok' if cond else 'FAIL':4s}  {name}  {detail}")
    if not cond:
        FAILURES.append(name)


def no_net(*a, **k):
    raise AssertionError("network must not be called")


# --- FCA ANSP -------------------------------------------------------------------------------

FCA_CURRENT = ("﻿Name of Company,International Securities Identification Number (ISIN),"
               "Aggregated net short position (%),Position date\n"
               "GSK Plc,GB00BN7SWP63,0.77,04/11/2026\n"
               "ROLLS-ROYCE HOLDINGS PLC,GB00B63H8491,1.50,20/11/2026\n"
               "ACME GROUP PLC,GB0000000011,0.40,20/11/2026\n"
               "ACME PLC,GB0000000029,0.30,20/11/2026\n").encode("utf-8")
FCA_HISTORIC = ("Name of Company,International Securities Identification Number (ISIN),"
                "Aggregated net short position (%),Position date,"
                "Date the aggregated net short position became historical\n"
                "GSK Plc,GB00BN7SWP63,1.18,20/08/2026,10/09/2026\n"
                "GSK Plc,GB00BN7SWP63,1.11,26/10/2026,04/11/2026\n"
                "OLD CO PLC,GB0000000037,0.25,01/08/2026,15/08/2026\n").encode("utf-8")


def fca_fetch(url):
    return FCA_CURRENT if url == fca_shorts.CURRENT else FCA_HISTORIC


def test_fca():
    cur = fca_shorts.current(fetch=fca_fetch)
    check("fca: BOM stripped, 4 rows", len(cur) == 4 and cur["company"].iloc[0] == "GSK Plc", str(list(cur.columns)))
    check("fca: dd/mm/yyyy parsed", cur["date"].iloc[0] == pd.Timestamp("2026-11-04"))
    r = fca_shorts.lookup("GSK.L", name="GSK plc", fetch=fca_fetch, name_fn=None, asof="2026-11-25")
    check("fca: exact name match", r["isin"] == "GB00BN7SWP63" and r["match_method"] == "name_exact", str(r.get("match_method")))
    check("fca: current ANSP", r["ansp_pct"] == 0.77 and r["position_date"] == "2026-11-04")
    check("fca: 30d-ago value from historic step series", r["pct_30d_ago"] == 1.11 and r["chg_30d_pp"] == -0.34,
          f"{r['pct_30d_ago']} {r['chg_30d_pp']}")
    check("fca: 90d-ago value", r["pct_90d_ago"] == 1.18, str(r["pct_90d_ago"]))
    rr = fca_shorts.lookup("RR.L", name="Rolls-Royce Holdings plc", fetch=fca_fetch, name_fn=None)
    check("fca: hyphen/legal-form normalisation", rr["isin"] == "GB00B63H8491", str(rr.get("isin")))
    amb = fca_shorts.lookup("ACM.L", name="Acme", fetch=fca_fetch, name_fn=None)
    check("fca: two issuers on one normalised name -> ambiguous, no value",
          amb["isin"] is None and amb["match_method"] == "ambiguous" and len(amb["candidates"]) == 2, str(amb))
    nl = fca_shorts.lookup("XYZ.L", isin="GB0000000045", fetch=fca_fetch, name_fn=None)
    check("fca: absent issuer is 'not listed', never 0", nl["ansp_pct"] is None and "not listed" in nl["status"], nl["status"])
    old = fca_shorts.lookup("OLD.L", isin="GB0000000037", fetch=fca_fetch, name_fn=None)
    check("fca: fell below threshold", old["ansp_pct"] is None and old["fell_below_threshold_on"] == "2026-08-15", str(old))
    check("fca: ISIN typed as ticker", fca_shorts.resolve("GB00BN7SWP63")["match_method"] == "ticker_is_isin")


# --- BoE / ONS / ECB ------------------------------------------------------------------------

BOE_CSV = (b"DATE,IUDBEDR,IUDSOIA,IUDSNPY,IUDMNPY,IUDLNPY\n"
           b"20 Nov 2025,4.0,3.97,4.10,4.50,5.10\n"
           b"21 Nov 2026,4.0,3.98,4.86,5.18,5.47\n"
           b"24 Nov 2026,4.0,3.98,,,\n")


def test_boe():
    df = boe_data.parse_csv(BOE_CSV)
    check("boe: dates parsed", df.index[-1] == pd.Timestamp("2026-11-24"))
    p = boe_data.pack(fetch=lambda url: BOE_CSV)
    check("boe: latest bank rate", p["bank_rate"]["value"] == 4.0 and p["bank_rate"]["date"] == "2026-11-24")
    check("boe: gilt takes last non-null obs", p["gilt_10y"]["value"] == 5.18 and p["gilt_10y"]["date"] == "2026-11-21")
    check("boe: 1y change", p["gilt_10y"]["chg_1y_pp"] == 0.68, str(p["gilt_10y"]["chg_1y_pp"]))
    check("boe: derived 10y-5y", p["derived"]["curve_10y_minus_5y_pp"] == 0.32, str(p["derived"]))
    try:
        boe_data.parse_csv(b"<html>error</html>")
        check("boe: HTML rejected", False)
    except ValueError:
        check("boe: HTML rejected", True)


ONS_JS = {"description": {"title": "CPI ANNUAL RATE"},
          "years": [{"date": "2025", "value": "3.0"}],
          "quarters": [{"date": "2026 Q3", "value": "3.7"}],
          "months": [{"date": "2026 SEP", "value": "3.8"}, {"date": "2026 OCT", "value": "3.6"}]}
ONS_SEARCH = {"items": [{"cdid": "D7G7", "dataset_id": "MM23",
                         "uri": "/economy/inflationandpriceindices/timeseries/d7g7/mm23"}]}


def test_ons():
    s, title, f = ons_data.parse_series(ONS_JS)
    check("ons: prefers months", f == "months" and s.iloc[-1] == 3.6 and s.index[-1] == pd.Timestamp("2026-10-01"))
    q, _, fq = ons_data.parse_series(ONS_JS, freq="quarters")
    check("ons: quarter dates", fq == "quarters" and q.index[0] == pd.Timestamp("2026-07-01"))
    uri = ons_data.resolve_uri("d7g7", "mm23", fetch=lambda url: ONS_SEARCH)
    check("ons: uri resolved via search", uri.endswith("/d7g7/mm23"))
    s2, meta = ons_data.series("D7G7", "MM23", fetch=lambda u: ONS_JS, uri_fetch=lambda u: ONS_SEARCH)
    check("ons: web data URL from uri", meta["source_url"] == "https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7g7/mm23/data")


ECB_CSV = (b"KEY,FREQ,TIME_PERIOD,OBS_VALUE\n"
           b"FM.D.U2.EUR.4F.KR.DFR.LEV,D,2025-11-25,2.0\n"
           b"FM.D.U2.EUR.4F.KR.DFR.LEV,D,2026-11-25,2.5\n")
ECB_M = (b"KEY,FREQ,TIME_PERIOD,OBS_VALUE\n"
         b"HICP.M.U2.N.000000.4D0.ANR,M,2026-09,3.8\n"
         b"HICP.M.U2.N.000000.4D0.ANR,M,2026-10,4.0\n")


def test_ecb():
    s = ecb_data.parse_csv(ECB_CSV)
    check("ecb: daily parsed", s.iloc[-1] == 2.5 and s.index[-1] == pd.Timestamp("2026-11-25"))
    m = ecb_data.parse_csv(ECB_M)
    check("ecb: monthly period parsed", m.index[-1] == pd.Timestamp("2026-10-01"))
    p = ecb_data.pack(fetch=lambda url: ECB_M if "/HICP/" in url else ECB_CSV)
    check("ecb: pack keys + 1y change", p["deposit_rate"]["value"] == 2.5 and p["deposit_rate"]["chg_1y"] == 0.5
          and p["hicp_yoy"]["value"] == 4.0 and p["errors"] == [], str(p["deposit_rate"]))
    check("ecb: HICP uses the live flow", ecb_data.SERIES["hicp_yoy"][0] == "HICP")


def test_macro_uk_europe():
    import macro_data
    out = macro_data.uk_europe(boe_fetch=lambda u: BOE_CSV, ons_fetch=lambda u: ONS_JS,
                               ons_uri_fetch=lambda u: ONS_SEARCH,
                               ecb_fetch=lambda u: ECB_M if "/HICP/" in u else ECB_CSV)
    d = out["derived"]
    check("macro uk_europe: real policy rate = bank rate - CPI", d["uk_real_policy_rate_pp"] == 0.4, str(d))
    check("macro uk_europe: BoE - ECB gap", d["boe_minus_ecb_policy_pp"] == 1.5, str(d))
    check("macro uk_europe: registered as a block", "uk_europe" in macro_data._BLOCKS)


# --- EIA ------------------------------------------------------------------------------------

EIA_HTML = """<html><body><table><tr><td>x</td></tr></table>
<table>
<tr><th>Year-Month</th><th>End Date</th><th>Value</th><th>End Date</th><th>Value</th></tr>
<tr><td>2025-Dec</td><td>12/26</td><td>400,100</td><td>01/02</td><td>399,000</td></tr>
<tr><td>2026-Jan</td><td>01/09</td><td>398,500</td><td></td><td></td></tr>
<tr><td>2026-Nov</td><td>11/13</td><td>417,797</td><td>11/20</td><td>418,906</td></tr>
</table></body></html>"""


def test_eia():
    s = eia_data.parse_dnav(EIA_HTML)
    check("eia: weekly unpacked", len(s) == 5 and s.iloc[-1] == 418906.0, str(s.to_dict()))
    check("eia: Dec row week ending Jan rolls the year", pd.Timestamp("2026-01-02") in s.index, str(list(s.index)))
    idx = pd.date_range("2020-01-03", "2026-11-20", freq="W-FRI")
    vals = pd.Series(400.0, index=idx)
    vals.iloc[-1] = 380.0
    st = eia_data.seasonal_stats(vals)
    check("eia: below every same-week peer -> pctile 0", st["same_week_pctile"] == 0.0 and st["vs_5y_avg_pct"] == -5.0, str(st))
    orig = os.environ.pop("EIA_API_KEY", None)
    try:
        inv = eia_data.inventory("wti", fetch=lambda u: EIA_HTML.replace("<td>2026-Nov", "<td>2026-Nov"))
    except ValueError as e:
        inv = {"error": str(e)}
    finally:
        if orig is not None:
            os.environ["EIA_API_KEY"] = orig
    check("eia: too-short history refused, not faked", "error" in inv and "not enough" in inv["error"], str(inv)[:120])
    check("eia: wti/brent alias to crude", eia_data.ALIASES["wti"] == "crude" and eia_data.ALIASES["brent"] == "crude")


def test_commodity_inventory_wiring():
    import commodity_carry as cc
    import positioning
    orig = (cc.yf_history, positioning.cot, eia_data.inventory)
    cc.yf_history = lambda *a, **k: (_ for _ in ()).throw(ValueError("offline"))
    positioning.cot = lambda m: {}
    eia_data.inventory = lambda key: {"same_week_pctile": 0.1, "label": "crude", "units": "kb", "level": 1.0,
                                      "week_ending": "2026-11-20", "read": "LOW", "route": "dnav_keyless"}
    try:
        out = cc.analyze("natgas")
        b = cc.analyze("brent")
    finally:
        cc.yf_history, positioning.cot, eia_data.inventory = orig
    check("commodity: inventory_pctile now numeric", out["inventory_pctile"] == 0.1, str(out.get("inventory_pctile")))
    check("commodity: inventory block attached", out["inventory"]["read"] == "LOW")
    check("commodity: brent labelled as US-crude proxy", "proxy" in b["inventory"].get("note", ""))
    g = cc.analyze("gold") if "gold" in cc.COMMODITIES else {"inventory_pctile": "n/a"}
    check("commodity: non-energy keeps the n/a string", str(g.get("inventory_pctile", "")).startswith("n/a"))


# --- Companies House ------------------------------------------------------------------------

def test_companies_house():
    orig = os.environ.pop("COMPANIES_HOUSE_API_KEY", None)
    try:
        r = companies_house.profile("GSK.L", name_fn=None)
        check("ch: no key -> plain n/a, no errors key", r["status"].startswith("n/a (manual") and "errors" not in r)
        check("ch: non-UK ticker -> n/a", companies_house.profile("NVDA")["status"].startswith("n/a — not a UK"))
        import run_pack
        check("ch: unconfigured / non-UK output grades ok, not empty",
              not run_pack.is_empty_payload(r) and not run_pack.is_empty_payload(companies_house.profile("NVDA")))
    finally:
        if orig is not None:
            os.environ["COMPANIES_HOUSE_API_KEY"] = orig
    hdr = companies_house.auth_header("abc")
    check("ch: basic auth is key + colon", hdr["Authorization"] == "Basic YWJjOg==", hdr["Authorization"])
    routes = {
        "/search/companies": {"items": [{"title": "GSK PLC", "company_number": "03888792", "company_status": "active"},
                                        {"title": "GSK CONSUMER LTD", "company_number": "1", "company_status": "active"}]},
        "/company/03888792": {"company_name": "GSK PLC", "company_status": "active", "date_of_creation": "1999-12-06",
                              "accounts": {"next_due": "2027-06-30", "overdue": False},
                              "confirmation_statement": {"overdue": True}},
        "/company/03888792/filing-history": {"items": [{"date": "2026-10-01", "type": "AA", "category": "accounts"}]},
        "/company/03888792/officers": {"active_count": 12, "items": [
            {"resigned_on": "2026-03-01"}, {"resigned_on": "2026-05-01"}, {"resigned_on": "2026-07-01"},
            {"appointed_on": "2026-08-01"}]},
    }

    def fetch(path):
        base = path.split("?")[0]
        if base == "/company/03888792/charges":
            raise ValueError("HTTP 404 for x")
        return routes[base]
    p = companies_house.profile("GSK.L", name="GSK plc", fetch=fetch, name_fn=None, asof="2026-11-25")
    check("ch: exact-name resolution", p["company_number"] == "03888792" and p["match_method"] == "name_exact", str(p.get("match_method")))
    check("ch: 404 charges = none, not an error", p["charges"]["total"] is None and p["errors"] == [], str(p["errors"]))
    check("ch: overdue confirmation + churn flagged",
          any("confirmation" in f for f in p["flags"]) and any("churn" in f for f in p["flags"]), str(p["flags"]))


# --- GDELT ----------------------------------------------------------------------------------

def test_gdelt():
    check("gdelt: default query drops legal form", gdelt_news.default_query("Rolls-Royce Holdings plc")
          == '"Rolls-Royce" sourcelang:english')
    sleeps = []
    calls = {"n": 0}
    good = json.dumps({"timeline": [{"series": "Average Tone", "data": [
        {"date": f"202611{d:02d}T000000Z", "value": -1.0 if d > 18 else 0.5} for d in range(1, 26)]}]}).encode()

    def fetch(url):
        calls["n"] += 1
        if calls["n"] == 1:
            return b"Please limit requests to one every 5 seconds or contact ..."
        return good
    js = gdelt_news.doc({"query": "x", "mode": "timelinetone"}, fetch=fetch, sleep=sleeps.append)
    check("gdelt: rate-limit text backs off then succeeds", sleeps == [6.0] and "timeline" in js, str(sleeps))
    s = gdelt_news.timeline(js)
    check("gdelt: timeline parsed", len(s) == 25 and s.index[0] == pd.Timestamp("2026-11-01"))

    def limited(url):
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
    out = gdelt_news.news("RR.L", query='"Rolls-Royce"', fetch=limited, sleep=lambda s: None, name_fn=None)
    check("gdelt: 429 degrades and skips later calls", out.get("status") == "degraded"
          and any("skipped" in e for e in out["errors"]) and out["headlines"] == [], str(out["errors"]))


# --- Short-interest null fix, crowding .L branch, TLS guard, http_get -----------------------

def test_short_interest_null():
    check("pct100: None stays None", common.pct100(None) is None)
    check("pct100: fraction to percent", common.pct100(0.0123) == 1.23)
    import crowding_metrics as cm
    check("crowding: missing SI is None, not 0.0", cm._free_short({})["short_pct_float"] is None)


def test_crowding_uk_branch():
    import crowding_metrics as cm
    fake_yf = SimpleNamespace(Ticker=lambda t: SimpleNamespace(info={"longName": "GSK plc"}))
    orig_yf, orig_borrow = cm.yf, cm.borrow_data
    cm.yf, cm.borrow_data = fake_yf, lambda t: None
    try:
        r = cm.borrow_status("GSK.L", uk_fn=lambda t, i: {"ansp_pct": 2.5, "chg_30d_pp": 0.4, "status": "listed"},
                             finra_fn=no_net)
        bad = cm.borrow_status("GSK.L", uk_fn=lambda t, i: (_ for _ in ()).throw(RuntimeError("fca down")),
                               finra_fn=no_net)
        us = cm.borrow_status("NVDA", uk_fn=no_net, finra_fn=lambda t: {"days_to_cover": 1.0})
    finally:
        cm.yf, cm.borrow_data = orig_yf, orig_borrow
    check("crowding: .L carries uk_net_shorts", r["uk_net_shorts"]["ansp_pct"] == 2.5 and r["errors"] == [])
    check("crowding: ANSP read", "FCA aggregate net short 2.50%" in r["read"] and "elevated" in r["read"], r["read"][-120:])
    check("crowding: FCA failure surfaces in errors", bad["errors"] and "fca_ansp" in bad["errors"][0])
    check("crowding: US name with no Yahoo SI uses FINRA", us.get("finra_short_interest") == {"days_to_cover": 1.0})


def test_tls_guard():
    saved = os.environ.pop("SSL_CERT_FILE", None)
    try:
        have = SimpleNamespace(cafile=common.__file__, capath=None)
        check("tls: usable system CA -> untouched", common._ensure_ca_bundle(have) is None and "SSL_CERT_FILE" not in os.environ)
        none = SimpleNamespace(cafile="/nonexistent/cert.pem", capath="/nonexistent")
        got = common._ensure_ca_bundle(none)
        check("tls: missing CA -> certifi bundle", got is None or (os.path.isfile(got) and os.environ.get("SSL_CERT_FILE") == got),
              str(got))
        os.environ["SSL_CERT_FILE"] = "/explicit.pem"
        check("tls: explicit SSL_CERT_FILE wins", common._ensure_ca_bundle(none) is None
              and os.environ["SSL_CERT_FILE"] == "/explicit.pem")
    finally:
        os.environ.pop("SSL_CERT_FILE", None)
        if saved is not None:
            os.environ["SSL_CERT_FILE"] = saved


def test_http_get_4xx():
    orig = common.urllib.request.urlopen

    def fake(req, timeout=30):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
    common.urllib.request.urlopen = fake
    try:
        try:
            common.http_get("https://example.invalid/x?key=secret", "t", cache=False)
            check("http_get: 404 -> ValueError", False)
        except ValueError as e:
            check("http_get: 404 -> ValueError without the query string", "secret" not in str(e), str(e))
    finally:
        common.urllib.request.urlopen = orig


if __name__ == "__main__":
    os.environ.setdefault("IC_CACHE_TTL", "0")
    test_fca()
    test_boe()
    test_ons()
    test_ecb()
    test_macro_uk_europe()
    test_eia()
    test_commodity_inventory_wiring()
    test_companies_house()
    test_gdelt()
    test_short_interest_null()
    test_crowding_uk_branch()
    test_tls_guard()
    test_http_get_4xx()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
