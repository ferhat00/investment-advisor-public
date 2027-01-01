"""Offline tests for the data layer and sizing: peer registry, pack status, fundamentals
staleness, filing facts, THESIS provenance, size_book and the trade ledger.

No network: live functions are injected or bypassed. Run: python tests/test_data_layer.py
"""
import json
import os
import shutil
import sys
import tempfile

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import filing_facts as ff  # noqa: E402
import market_data as md  # noqa: E402
import provenance_check as pv  # noqa: E402
import run_pack as rp  # noqa: E402
import sector_screen as ss  # noqa: E402
import portfolio_context as pcx  # noqa: E402
import size_book as sb  # noqa: E402
import trade_stats as ts  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def near(a, b, tol=1e-6):
    return a is not None and abs(a - b) <= tol


# --------------------------------------------------------------------------- peers
def test_peers():
    reg = ss.load_registry()
    names = reg["names"]
    check("registry: every name has 3-6 peers and a sector",
          all(3 <= len(v["peers"]) <= 6 and v.get("sector") for v in names.values()),
          str([k for k, v in names.items() if not 3 <= len(v["peers"]) <= 6]))
    check("registry: no name lists itself", all(k not in v["peers"] for k, v in names.items()))
    check("registry: sectors use the yfinance vocabulary",
          all(v["sector"] in ss.SECTOR_ETF for v in names.values()))
    check("registry: every EU sector has a regional ETF", set(reg["sector_etf"]["EU"]) >= set(ss.SECTOR_ETF) - {"Real Estate"})

    no_net = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network must not be called"))
    r = ss.resolve_peers("ENR.DE", reg=reg, info_fn=no_net, screen_fn=no_net)
    check("ENR.DE resolves from the registry with >= 4 peers, no network",
          r["status"] == "ok" and r["source"] == "registry" and len(r["peers"]) >= 4 and r["gaps"] is None, str(r))
    check("ENR.DE benchmark is the EU industrials ETF, not a US SPDR",
          r["benchmark"] == reg["sector_etf"]["EU"]["Industrials"] and r["benchmark_kind"] == "sector_etf")
    check("bare root finds the single registered listing", ss.resolve_peers("ENR", reg=reg, info_fn=no_net)["registry_key"] == "ENR.DE")
    check("--n caps the list", len(ss.resolve_peers("NVDA", n=2, reg=reg, info_fn=no_net)["peers"]) == 2)
    ant = ss.resolve_peers("ANT", reg=reg, info_fn=no_net, screen_fn=no_net)
    check("ANT resolves from the registry without network",
          ant["status"] == "ok" and ant["source"] == "registry"
          and ant["peers"] == ["GOOGL", "MSFT", "AMZN", "PLTR", "CRWV"], str(ant))
    check("ANT uses the US technology sector benchmark", ss.benchmark_for("ANT", "Technology", reg) == ("XLK", "sector_etf"))

    r = ss.resolve_peers("ZZZZ.DE", reg=reg, info_fn=lambda t, e: {}, screen_fn=no_net)
    check("unknown non-US line: degraded with a gap, never an empty success",
          r["status"] == "degraded" and r["peers"] == [] and r["gaps"] and "config/peers.json" in r["gaps"][0], str(r))
    check("unknown non-US line does not get US fallback peers", "MSFT" not in r["peers"])
    r = ss.resolve_peers("ZZZZ", reg=reg, info_fn=lambda t, e: {"sector": "Technology"}, screen_fn=no_net)
    check("unknown US line: sector fallback, labelled", r["source"] == "fallback-map" and r["status"] == "ok" and len(r["peers"]) == 5)
    r = ss.resolve_peers("ZZZZ", reg=reg, info_fn=lambda t, e: {"sector": "Technology", "industryKey": "semis"},
                         screen_fn=lambda k, t: ["AAA", "BBB", "CCC", "DDD"])
    check("industry screen is used when Yahoo answers", r["source"] == "yfinance-industry" and r["peers"] == ["AAA", "BBB", "CCC", "DDD"])
    r = ss.resolve_peers("ZZZZ", reg=reg, info_fn=lambda t, e: {}, screen_fn=no_net)
    check("unknown US line with no sector: degraded", r["status"] == "degraded" and r["peers"] == [])

    check("benchmark: UK line falls back to the home index", ss.benchmark_for("HLN.L", "Consumer Defensive", reg) == ("ISF.L", "region_index"))
    check("benchmark: US line uses the SPDR", ss.benchmark_for("NVDA", "Technology", reg) == ("XLK", "sector_etf"))
    check("benchmark: unknown sector on a US line is None", ss.benchmark_for("NVDA", None, reg) == (None, None))

    idx = pd.bdate_range("2026-01-01", periods=260)
    frame = lambda t, b: (pd.DataFrame({"t": [100 + i * 0.5 for i in range(260)], "b": [100.0] * 260}, index=idx), False)
    r = ss.rs_payload("ENR.DE", reg=reg, info_fn=no_net, frame_fn=frame)
    check("rs: rising line vs flat benchmark is leadership", r["status"] == "ok" and r["read"] == "leadership"
          and r["sector_etf"] == "EXH4.DE" and r["relative_return_pct"]["3m"] > 0, str(r)[:160])
    r = ss.rs_payload("HLN.L", reg=reg, info_fn=no_net, frame_fn=frame)
    check("rs: home-index benchmark is disclosed", r["benchmark_kind"] == "region_index" and "home-market" in r["benchmark_note"])
    r = ss.rs_payload("ZZZZ", reg=reg, info_fn=lambda t, e: {}, frame_fn=frame)
    check("rs: no benchmark is degraded, not an error", r["status"] == "degraded" and r["gaps"])
    short = lambda t, b: (pd.DataFrame({"t": [1.0] * 10, "b": [1.0] * 10}, index=idx[:10]), False)
    check("rs: too little overlap is degraded", ss.rs_payload("NVDA", reg=reg, info_fn=no_net, frame_fn=short)["status"] == "degraded")


# --------------------------------------------------------------------------- pack status
def test_pack_status():
    e = rp.is_empty_payload
    check("empty: {} and []", e({}) and e([]))
    check("empty: only identity keys + nulls", e({"ticker": "X", "as_of": "2026-01-01", "peers": [], "sector": None, "gaps": ["x"]}))
    check("not empty: one real value", not e({"ticker": "X", "pe": 12.0}) and not e({"flag": False}) and not e({"n": 0}))
    c = lambda obj, rc=0: rp.classify(rc, json.dumps(obj), "", True, ROOT, ROOT)[0]
    check("classify: tool-reported degraded wins", c({"ticker": "X", "status": "degraded", "peers": [], "gaps": ["none"]}) == "degraded")
    check("classify: all-null payload is empty", c({"ticker": "X", "pe": None, "rows": []}) == "empty")
    check("classify: data + gaps is degraded", c({"ticker": "X", "pe": 3, "gaps": ["g"]}) == "degraded")
    check("classify: data is ok", c({"ticker": "X", "pe": 3}) == "ok")
    check("classify: error still fails", c({"error": "boom"}) == "failed" and c({"pe": 3}, rc=1) == "failed")
    check("empty is a known status and needs attention", "empty" in rp.STATUSES)

    recs = [{"job": "valuation_dcf", "status": "ok"}, {"job": "technicals", "status": "ok"},
            {"job": "quality", "status": "failed"}, {"job": "forensic", "status": "ok", "warnings": ["w"]}]
    rp.mark_stale(recs, "STALE FUNDAMENTALS: x")
    check("mark_stale: statement-driven ok jobs become degraded",
          [r["status"] for r in recs] == ["degraded", "ok", "failed", "degraded"]
          and recs[0]["warnings"] == ["STALE FUNDAMENTALS: x"] and recs[3]["warnings"] == ["w", "STALE FUNDAMENTALS: x"])
    tmp = tempfile.mkdtemp()
    try:
        check("stale_fundamentals: no pack -> None", rp.stale_fundamentals(tmp) is None)
        json.dump({"fundamentals": {"stale": False}}, open(os.path.join(tmp, "data_pack.json"), "w"))
        check("stale_fundamentals: fresh -> None", rp.stale_fundamentals(tmp) is None)
        json.dump({"fundamentals": {"stale": True, "banner": "B"}}, open(os.path.join(tmp, "data_pack.json"), "w"))
        check("stale_fundamentals: stale -> block", rp.stale_fundamentals(tmp)["banner"] == "B")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- staleness
def test_staleness():
    f = md.fundamentals_staleness
    r = f(["2025-09-30", "2024-09-30"], "2026-11-11", "2026-11-11")   # the ENR FY26 results day
    check("ENR replay: FY26 printed, pack still on FY25 -> stale",
          r["stale"] is True and r["latest_fiscal_period_end"] == "2025-09-30" and r["age_days"] == 407
          and "STALE FUNDAMENTALS" in r["banner"] and "filing_facts" in r["banner"], str(r))
    r = f(["2025-12-31"], "2026-10-28", "2026-11-12")
    check("December year-end, Q3 print: not stale", r["stale"] is False and r["banner"] is None, str(r))
    r = f(["2025-12-31"], "2027-02-10", "2027-02-12")
    check("December year-end after the next FY print: stale", r["stale"] is True)
    r = f(["2025-06-30"], None, "2026-11-12")
    check("no earnings date but > 440 days old: stale", r["stale"] is True and "days old" in r["reason"])
    r = f(["2026-06-30"], None, "2026-11-12")
    check("no earnings date, recent year-end: not stale", r["stale"] is False)
    r = f([], "2026-11-11", "2026-11-12")
    check("no fiscal years: unknown, not a false all-clear", r["stale"] is None and "unknown" in r["reason"])
    r = f(["2024-09-30", "2025-09-30"], "2026-11-11", "2026-11-11")
    check("order of fiscal_years does not matter", r["latest_fiscal_period_end"] == "2025-09-30")


def test_price_stats_history():
    def frame(n):
        out = pd.DataFrame({"Close": [float(i) for i in range(1, n + 1)]},
                           index=pd.bdate_range("2026-01-01", periods=n))
        out.attrs["price_source"] = "test"
        return out

    short = md.price_stats(frame(21))
    check("price stats: 21 rows do not crash or invent long lookbacks",
          short["history_rows"] == 21 and short["ret_1m_pct"] is None
          and short["ret_3m_pct"] is None and short["ret_1y_pct"] is None
          and short["vol_1y_ann_pct"] is None and short["max_dd_5y_pct"] is None
          and short["off_52w_high_pct"] is None, str(short))
    check("price stats: available-window fields remain explicit",
          short["max_dd_available_pct"] is not None and short["off_available_high_pct"] is not None
          and short["vol_available_ann_pct"] is not None)
    long = md.price_stats(frame(300))
    check("price stats: supported lookbacks still compute",
          long["ret_1m_pct"] is not None and long["ret_3m_pct"] is not None
          and long["ret_1y_pct"] is not None and long["vol_1y_ann_pct"] is not None
          and long["off_52w_high_pct"] is not None and long["max_dd_5y_pct"] is None)


# --------------------------------------------------------------------------- filing facts
def test_filing_facts():
    good = {"metric": "revenue", "value": 39100, "unit": "EURm", "period_end": "2026-09-30", "basis": "reported",
            "source_url": "https://example.com/fy26.pdf", "locator": "p.3 key figures",
            "quote": "Revenue rose 13% to EUR 39.1 billion"}
    check("valid fact", ff.validate([good]) == [])
    check("not a list", ff.validate({"a": 1}) != [])
    bad = lambda **kw: ff.validate([dict(good, **kw)])
    check("missing source_url", any("source_url" in e for e in bad(source_url="")))
    check("non-numeric value", any("number" in e for e in bad(value="39.1bn")))
    check("bad date", any("period_end" in e for e in bad(period_end="FY26")))
    check("bad basis", any("basis" in e for e in bad(basis="estimated")))
    check("reported figure without its quote", any("quote" in e for e in bad(quote="")))
    check("over-long quote", any("chars" in e for e in bad(quote="x" * 301)))
    check("non-http source", any("http" in e for e in bad(source_url="file:///tmp/x.pdf")))
    check("XBRL fact needs no quote", ff.validate([dict(good, locator="XBRL us-gaap:Revenues", quote="")]) == [])
    der = dict(good, metric="margin", basis="derived", quote="", derived_from=["revenue", "ebit"])
    check("derived needs its inputs present", any("ebit" in e for e in ff.validate([good, der])))
    check("derived with inputs present", ff.validate([good, dict(good, metric="ebit", value=3000), der]) == [])
    check("derived without derived_from", any("derived_from" in e for e in ff.validate([dict(der, derived_from=[])])))
    lt = ff.latest([dict(good, period_end="2025-09-30", value=1), good, dict(good, basis="guided", value=3)])
    check("latest: newest period, reported beats guided on a tie", lt["revenue"]["value"] == 39100)
    check("numbers()", ff.numbers([good, {"value": True}, {"value": "x"}]) == [39100])

    def row(val, start, end, filed, form, fy=2026, fp="FY"):
        return {"val": val, "start": start, "end": end, "filed": filed, "form": form, "fy": fy, "fp": fp, "accn": "0001-26-000001"}
    cf = {"entityName": "T", "facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [row(10, "2020-01-01", "2020-12-31", "2021-02-01", "10-K")]}},   # dead tag
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
            row(100, "2024-01-01", "2024-12-31", "2025-02-01", "10-K"),
            row(120, "2025-01-01", "2025-12-31", "2026-02-01", "10-K"),
            row(125, "2025-01-01", "2025-12-31", "2026-06-01", "10-K/A"),     # restatement
            row(33, "2026-04-01", "2026-06-30", "2026-08-01", "10-Q", fp="Q2"),
            row(999, "2025-01-01", "2025-12-31", "2026-03-01", "DEF 14A")]}},  # not a financial filing
        "Assets": {"units": {"USD": [row(500, None, "2025-12-31", "2026-02-01", "10-K"),
                                     row(520, None, "2026-06-30", "2026-08-01", "10-Q")]}}}}}
    out = ff.extract_companyfacts(cf, 1234)
    get = lambda m, p: next((r for r in out if r["metric"] == m and r["period"] == p), None)
    check("companyfacts: latest annual pools aliases and takes the restated value",
          get("revenue", "annual")["value"] == 125 and get("revenue", "annual")["period_end"] == "2025-12-31"
          and "RevenueFromContract" in get("revenue", "annual")["locator"], str(get("revenue", "annual")))
    check("companyfacts: quarter value", get("revenue", "quarter")["value"] == 33)
    check("companyfacts: instant metric by form", get("total_assets", "annual")["value"] == 500 and get("total_assets", "quarter")["value"] == 520)
    check("companyfacts: the proxy statement is ignored", all(r["value"] != 999 for r in out))
    check("companyfacts: output validates as filing_facts", ff.validate(out) == [])
    check("companyfacts: source_url points at the accession",
          get("revenue", "annual")["source_url"] == "https://www.sec.gov/Archives/edgar/data/1234/000126000001/")
    pit = ff.extract_companyfacts(cf, 1234, asof="2026-03-15")
    check("companyfacts: --asof is point-in-time (no later restatement, no later quarter)",
          next(r for r in pit if r["metric"] == "revenue" and r["period"] == "annual")["value"] == 120
          and not any(r["metric"] == "revenue" and r["period"] == "quarter" for r in pit))
    old = ff.extract_companyfacts(cf, 1234, asof="2021-06-01")
    check("companyfacts: an old as-of date sees the tag in use then", [r["value"] for r in old if r["metric"] == "revenue"] == [10])
    check("companyfacts: empty input", ff.extract_companyfacts({}, 1) == [])


# --------------------------------------------------------------------------- provenance
def _run_dir(tmp, thesis, facts=None):
    os.makedirs(os.path.join(tmp, "reports"))
    json.dump({"quote": {"price": 132.46, "market_cap": 61_800_000_000, "roe": 0.158},
               "prices": [float(i) for i in range(400)], "margins": {"gross": 0.3871}},
              open(os.path.join(tmp, "data_pack.json"), "w"))
    json.dump({"fair_value": 154.9, "scenarios": {"bull": 171.0, "base": 128.0, "bear": 87.0}},
              open(os.path.join(tmp, "valuation_dcf.json"), "w"))
    with open(os.path.join(tmp, "SHARED_DIGEST.md"), "w", encoding="utf-8") as fh:
        fh.write("Order backlog 47.3bn at year end.\n")
    with open(os.path.join(tmp, "reports", "fundamental.md"), "w", encoding="utf-8") as fh:
        fh.write("Entry at or below 121.50.\n")
    if facts is not None:
        os.makedirs(os.path.join(tmp, "sources"))
        json.dump(facts, open(os.path.join(tmp, "sources", "filing_facts.json"), "w"))
    with open(os.path.join(tmp, "THESIS.md"), "w", encoding="utf-8") as fh:
        fh.write(thesis)


CLEAN = """# XMPL — Investment Thesis — 2026-11-18
## Decision card
| Call | WAIT-FOR | entry 121.50 |
## 0. Snapshot
Price 132.46, market cap 61.8bn, ROE 15.8%, gross margin 38.7%. Backlog 47.3bn.
## 2. Scenario tree
Bull 171 (25%), base 128 (45%), bear 87 (30%).
Probability-weighted EV 126.45, fair value 154.9, upside to fair value 16.9%.
## 3. CIO hard call
Review on 2027-03-05. See DEC-20261118-100000 and §2. 3 tranches.
## 8. Appendix
An unsourced 987.65 down here is outside the checked sections.
"""


def test_provenance():
    tmp = tempfile.mkdtemp()
    try:
        _run_dir(tmp, CLEAN)
        src = pv.load_sources(tmp)
        check("sources: long numeric arrays are not facts", 399.0 not in src["pack"] and 132.46 in src["pack"])
        res = pv.check(CLEAN, src)
        check("clean memo passes", res["ok"] and res["unsourced"] == [], str(res["unsourced"]))
        by = res["by_source"]
        check("numbers are attributed to pack / digest / reports / derived",
              by.get("pack", 0) >= 8 and by.get("digest") == 1 and by.get("reports") == 1 and by.get("derived", 0) >= 2, str(by))
        check("billions and fraction-as-percent restatements match", res["ok"])
        check("dates, DEC ids, years, small counts and section refs are not checked",
              not any(r in json.dumps(res) for r in ("20261118", '"2027"', '"100000"')))
        check("sections after the default window (7) are not checked", res["numbers_checked"] < 25)
        check("false-accept rate is reported", res["false_accept_rate"] is not None and 0 <= res["false_accept_rate"] <= 1)

        bad = CLEAN.replace("Price 132.46", "Price 132.96").replace("ROE 15.8%", "ROE 51.8%")
        res = pv.check(bad, src)
        got = sorted(u["number"] for u in res["unsourced"])
        # the upside % was derived from the price, so a wrong price un-sources it too
        check("a wrong price, the upside derived from it, and a transposed percentage are all caught",
              not res["ok"] and got == ["132.96", "16.9", "51.8"], str(got))
        check("unsourced rows carry line and context", all(u["line"] and "context" in u for u in res["unsourced"]) and res["fix"])
        check("precision matters: 132.5 matches 132.46, 132.9 does not",
              pv.check("## 0. S\nPrice 132.5 today\n", src)["ok"] and not pv.check("## 0. S\nPrice 132.9 today\n", src)["ok"])
        check("--allow accepts a named number", pv.check(bad, src, allow=(132.96, 51.8, 16.9))["ok"])

        hand = CLEAN.replace("Backlog 47.3bn.", "Backlog 47.3bn. FY27 EPS guide 7.85.")
        check("a hand-entered figure is unsourced...", [u["number"] for u in pv.check(hand, src)["unsourced"]] == ["7.85"])
        # --- default window now reaches section 7 (book / sizing) ---
        check("default --through covers the portfolio-fit section", pv.DEFAULT_THROUGH == 7)
        sized = CLEAN.replace("## 8. Appendix", "## 7. Portfolio fit\nNAV 64250.75, tranche 1605.0, AI cluster 23.4%.\n## 8. Appendix")
        res = pv.check(sized, src)
        got = sorted(u["number"] for u in res["unsourced"])
        check("section 7 numbers are checked by default", got == ["1605.0", "23.4", "64250.75"], str(got))
        check("...and were skipped by the old window (--through 3)", pv.check(sized, src, through=3)["ok"])
        # --- pence prices are data, unit suffixes are not ---
        json.dump({"px": 2745.0, "fv_gbp": 34.15}, open(os.path.join(tmp, "uk.json"), "w"))
        src2 = pv.load_sources(tmp)
        pence = "## 0. S\nLast 2745p, fair value 3415p, but 5y CAGR 3x over 12m.\n"
        res = pv.check(pence, src2)
        check("pence prices are checked: 2745p traces to the pack, 3415p to a value held in pounds",
              res["ok"] and res["numbers_checked"] == 2, str((res["numbers_checked"], res["unsourced"])))
        res = pv.check("## 0. S\nLast 2747p today\n", src2)
        check("a wrong pence price is caught", [u["number"] for u in res["unsourced"]] == ["2747"], str(res["unsourced"]))
        check("5y / 3x / 12m style suffixes are still not numbers to check",
              pv.check("## 0. S\nPrice 132.46 over 5y, 25y, 3x, 52w, 200d.\n", src)["numbers_checked"] == 1)
        # --- zero numbers checked is a failure ---
        res = pv.check("## 0. S\nNo figures here at all.\n", src)
        check("zero numbers checked fails with a reason",
              res["ok"] is False and res["reason"] == "no numbers checked" and res["numbers_checked"] == 0, str(res["reason"]))
        # --- derived matches get their own false-accept rate ---
        res = pv.check(CLEAN, src)
        check("derived matches are counted and have a second, clearly named false-accept rate",
              res["derived_matches"] >= 2 and res["false_accept_rate_incl_derived"] is not None
              and res["false_accept_rate_incl_derived"] >= res["false_accept_rate"] - 0.05
              and "false_accept_rate" in res, str((res["false_accept_rate"], res["false_accept_rate_incl_derived"])))
        shutil.rmtree(tmp)
        os.makedirs(tmp)
        _run_dir(tmp, hand, facts=[{"metric": "eps_guide", "value": 7.85, "unit": "EUR", "period_end": "2027-09-30",
                                    "basis": "guided", "source_url": "https://example.com/r.pdf", "locator": "p.2",
                                    "quote": "We expect EPS of around EUR 7.85"}])
        res = pv.check(hand, pv.load_sources(tmp))
        check("...until it is in sources/filing_facts.json", res["ok"] and res["by_source"].get("facts", 0) >= 1, str(res["by_source"]))
        check("derived arithmetic only uses nearby lines",
              not pv.check("## 0. S\nPrice 132.46\n\n\n\n\n\nfair value 154.9\nGap 22.44\n", src)["ok"]
              and pv.check("## 0. S\nPrice 132.46, fair value 154.9\nGap 22.44\n", src)["ok"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- sizing
FRESH_SNAP = {"taken_utc": "2026-11-12T09:30:00Z", "source": "live", "age_hours": 1.0, "age_days": 0, "stale": False}


def test_size_book():
    costs = sb.load_costs()
    check("shrink: no track record -> equal weights", sb.shrink([0.7, 0.2, 0.1], 0, 20) == [1 / 3] * 3)
    s = sb.shrink([0.7, 0.2, 0.1], 20, 20)
    check("shrink: n = k -> halfway to equal weights, still sums to 1",
          near(s[0], 0.5 * 0.7 + 0.5 / 3) and near(sum(s), 1.0))
    check("shrink: a long record leaves the view nearly intact", abs(sb.shrink([0.7, 0.3], 2000, 20)[0] - 0.7) < 0.003)
    check("kelly: edge / variance, zero when edge <= 0", near(sb.kelly_fraction(0.1, 0.04), 2.5) and sb.kelly_fraction(-0.1, 0.04) == 0.0)

    c, parts = sb.round_trip_cost("BARC.L", 2000, costs, hold_ccy="GBP")
    check("UK share: 0.5% stamp duty, no FX", near(parts["stamp_duty"], 0.5) and parts["fx"] == 0.0 and c > 0.005)
    c2, parts2 = sb.round_trip_cost("SGLN.L", 2000, costs, stamp=False, hold_ccy="GBP")
    check("UK ETC with --no-stamp: no stamp duty", parts2["stamp_duty"] == 0.0 and c2 < c)
    small, ps = sb.round_trip_cost("NVDA", 800, costs)
    big, pb = sb.round_trip_cost("NVDA", 20000, costs)
    fx_min = 2 * (costs["fx"]["min_usd"] / costs["fx"]["usd_per_gbp"]) / 800
    check("USD line: the FX minimum bites on a small tranche", near(ps["fx"], round(fx_min * 100, 3), 1e-3) and ps["fx"] > 0.3)
    check("USD line: costs fall as the tranche grows", big < small and pb["fx"] < 0.05)

    scen = [{"name": "bull", "target": 180.0, "p": 0.35}, {"name": "base", "target": 135.0, "p": 0.45},
            {"name": "bear", "target": 85.0, "p": 0.20}]
    r = sb.size("ENR.DE", 120.0, scen, 90000, costs, vol=0.45, track_n=65, skill=1.0)
    check("positive edge: a size on the 0.25% grid with a named binding constraint",
          r["size_pct_nav"] > 0 and near(r["size_pct_nav"] / 0.25, round(r["size_pct_nav"] / 0.25)) and r["binding"]
          and r["tranche_gbp"] == round(r["size_pct_nav"] / 100 * 90000), str({k: r[k] for k in ("size_pct_nav", "binding")}))
    check("size is the smallest cap, rounded down", r["size_pct_nav"] <= min(r["caps_pct_nav"].values()) + 1e-9)
    check("shrinkage lowers the edge of a bullish tree", r["edge_pct"] < r["edge_stated_pct"])
    check("trace explains every step", len(r["trace"]) >= 4 and any("quarter Kelly" in t for t in r["trace"]))
    check("advisory flag", r["advisory"] is True and "nothing is placed" in r["note"])

    r0 = sb.size("ENR.DE", 132.0, [{"name": "bull", "target": 171.0, "p": .25}, {"name": "base", "target": 128.0, "p": .45},
                                   {"name": "bear", "target": 87.0, "p": .30}], 90000, costs, vol=0.45, track_n=65, skill=1.0)
    check("no edge after costs -> size 0, and it says why", r0["size_pct_nav"] == 0.0 and "no positive edge" in r0["binding"])

    book = {"nav": 100000.0, "cash": 6000.0, "snapshot": FRESH_SNAP, "rows": [{"ticker": "NVDA", "gbp": 30000.0, "cluster": "ai"},
                                                      {"ticker": "GOOGL", "gbp": 19500.0, "cluster": "ai"}]}
    rb = sb.size("ENR.DE", 120.0, scen, 100000, costs, book=book, vol=0.45, track_n=65, skill=1.0)
    check("book: AI cluster at 49.5% leaves 0.5% headroom and binds",
          rb["size_pct_nav"] == 0.0 or rb["size_pct_nav"] <= 0.5, str(rb["size_pct_nav"]))
    check("book: the binding constraint names the cluster cap or the tranche minimum",
          "cluster cap" in rb["binding"] or "tranche minimum" in rb["binding"], rb["binding"])
    book2 = {"nav": 200000.0, "cash": 11000.0, "snapshot": FRESH_SNAP, "rows": []}
    rc = sb.size("NVDA", 100.0, [{"name": "bull", "target": 160.0, "p": .5}, {"name": "bear", "target": 80.0, "p": .5}],
                 200000, costs, book=book2, track_n=200, skill=1.0)
    check("book: cash 5.5% vs a 5% floor binds at 0.5%", rc["size_pct_nav"] == 0.5 and "cash floor" in rc["binding"], str(rc["binding"]))
    held = {"nav": 100000.0, "cash": 30000.0, "snapshot": FRESH_SNAP, "rows": [{"ticker": "ENR", "gbp": 9000.0, "cluster": "ai"}]}
    rh = sb.size("ENR.DE", 100.0, [{"name": "bull", "target": 200.0, "p": .6}, {"name": "bear", "target": 90.0, "p": .4}],
                 100000, costs, book=held, track_n=500, skill=1.0)
    check("book: an existing 9% holding leaves 1% under the single-name convention",
          rh["size_pct_nav"] == 1.0 and "single-name" in rh["binding"], str((rh["size_pct_nav"], rh["binding"])))
    tiny = sb.size("NVDA", 100.0, [{"name": "bull", "target": 104.0, "p": .6}, {"name": "bear", "target": 97.0, "p": .4}],
                   20000, costs, vol=3.0, track_n=500, skill=1.0)
    check("a size below the tranche minimum is refused, not rounded up",
          tiny["size_pct_nav"] == 0.0 and ("tranche minimum" in tiny["binding"] or "no positive edge" in tiny["binding"]))

    # book snapshot provenance: refuse stale / copied / unverified, allow explicitly, fresh sizes as usual
    bscen = [{"name": "bull", "target": 160.0, "p": .5}, {"name": "bear", "target": 80.0, "p": .5}]
    nosnap = {"nav": 200000.0, "cash": 60000.0, "rows": []}
    banner = "STALE BOOK SNAPSHOT (copied from 2099-11-11-KO): re-pull positions before sizing any BUY"
    stale = {**nosnap, "snapshot": {"source": "copied_from:2099-11-11-KO", "stale": True, "banner": banner}}
    fresh = {**nosnap, "snapshot": FRESH_SNAP}
    for nm, bk in (("absent snapshot block", nosnap), ("stale snapshot", stale)):
        rr = sb.size("NVDA", 100.0, bscen, 200000, costs, book=bk, track_n=200, skill=1.0)
        check(f"stale book: {nm} is refused with null sizes",
              rr["size_pct_nav"] is None and rr["tranche_gbp"] is None
              and rr["refused"] == "stale, copied or unverified book snapshot" and rr["banner"], str(rr))
    check("stale book: the copied banner is carried", "copied from 2099-11-11-KO" in sb.size(
        "NVDA", 100.0, bscen, 200000, costs, book=stale, track_n=200, skill=1.0)["banner"])
    ra = sb.size("NVDA", 100.0, bscen, 200000, costs, book=stale, track_n=200, skill=1.0, allow_stale_book=True)
    check("stale book: allow_stale_book sizes and flags it",
          ra["size_pct_nav"] > 0 and ra["allow_stale_book"] is True and "STALE" in ra["snapshot_warning"] and "refused" not in ra)
    rf = sb.size("NVDA", 100.0, bscen, 200000, costs, book=fresh, track_n=200, skill=1.0)
    check("fresh book: sizes, no refusal, no warning",
          rf["size_pct_nav"] > 0 and "refused" not in rf and "snapshot_warning" not in rf and "allow_stale_book" not in rf)
    rn = sb.size("NVDA", 100.0, bscen, 200000, costs, book=None, track_n=200, skill=1.0)
    check("no book at all: today's behaviour (sizes)", rn["size_pct_nav"] > 0 and "refused" not in rn)


def test_snapshot_block():
    now = "2026-11-12T12:00:00Z"
    live = pcx.snapshot_block("2026-11-12T09:30:00Z", None, {"as_of": "2026-11-12"}, now)
    check("snapshot: --taken-utc -> live, hours-based age, fresh",
          live["source"] == "live" and live["age_hours"] == 2.5 and live["age_days"] == 0
          and live["stale"] is False and "banner" not in live and live["taken_utc"] == "2026-11-12T09:30:00Z", str(live))
    old = pcx.snapshot_block("2026-11-11T09:00:00Z", None, {}, now)
    check("snapshot: over 24 hours -> stale with banner", old["stale"] and old["age_hours"] == 27.0
          and old["age_days"] == 1 and "STALE BOOK SNAPSHOT" in old["banner"], str(old))
    edge = pcx.snapshot_block("2026-11-11T12:00:00Z", None, {}, now)
    check("snapshot: exactly 24h is not stale", edge["stale"] is False)
    cp = pcx.snapshot_block(None, "2099-11-11-KO", {"as_of": "2026-11-11"}, now)
    check("snapshot: copied-from is always stale and says so", cp["source"] == "copied_from:2099-11-11-KO" and cp["stale"]
          and cp["banner"] == "STALE BOOK SNAPSHOT (copied from 2099-11-11-KO): re-pull positions before sizing any BUY", str(cp))
    cp2 = pcx.snapshot_block("2026-11-12T11:00:00Z", "2099-11-11-KO", {}, now)
    check("snapshot: copied + taken-utc computes age from the original pull but stays stale",
          cp2["stale"] and cp2["age_hours"] == 1.0 and cp2["source"].startswith("copied_from:"))
    unk = pcx.snapshot_block(None, None, {"as_of": "2026-11-11"}, now)
    check("snapshot: neither flag -> unknown, stale, banner, block present",
          unk["source"] == "unknown" and unk["stale"] and unk["taken_utc"] is None
          and unk["banner"] == "BOOK SNAPSHOT PROVENANCE UNKNOWN: pass --taken-utc or --copied-from", str(unk))
    raw_ts = pcx.snapshot_block(None, None, {"as_of": "2026-11-12", "pulled_at": "2026-11-12T10:00:00+00:00"}, now)
    check("snapshot: a timestamp field in the raw pull is the fallback", raw_ts["source"] == "live"
          and raw_ts["age_hours"] == 2.0 and raw_ts["stale"] is False)
    check("snapshot: a date-only as_of is not a timestamp",
          pcx.snapshot_block(None, None, {"as_of": "2026-11-12"}, now)["source"] == "unknown")
    try:
        pcx.snapshot_block("yesterday", None, {}, now)
        bad = False
    except ValueError:
        bad = True
    check("snapshot: a malformed --taken-utc is an error", bad)
    # pending names shown both ways, no rule change. The taxonomy has no pending entry now (AMD was
    # classified into the AI cluster), so a fictitious pending name is injected and restored.
    rows = [{"ticker": "NVDA", "gbp": 45000.0}, {"ticker": "PNDX", "gbp": 8000.0}]
    real_pending = pcx.PENDING
    try:
        pcx.PENDING = {"PNDX": {"ticker": "PNDX", "question": "Is PNDX an AI name?"}}
        r = pcx.ai_incl_pending(rows, 45000.0, 100000.0)
        r2 = pcx.ai_incl_pending(rows[:1], 45000.0, 100000.0)
    finally:
        pcx.PENDING = real_pending
    check("pending: PNDX counted in the incl_pending reading, breach flagged, note says all pending counted",
          near(r["ai_cluster_pct_incl_pending"], 0.53) and r["ai_cap_breached_incl_pending"] is True
          and r["ai_pending_names"] == ["PNDX"] and "ALL held pending" in r["pending_note"], str(r))
    check("pending: nothing pending held -> same weight, no breach, no note",
          near(r2["ai_cluster_pct_incl_pending"], 0.45) and r2["ai_cap_breached_incl_pending"] is False
          and r2["pending_note"] is None)


def test_transaction_tax():
    from common import transaction_tax_rate as ttr
    costs = sb.load_costs()
    tt = costs["transaction_tax"]
    check("transaction_tax: table parses with review date, notes and per-suffix status",
          tt["reviewed"] == "2026-11-17" and set(tt["by_suffix"]) == {"HK", "PA", "MI", "MC", "IR", ""}
          and "DE" in tt["none_found"]["suffixes"] and "SW" in tt["none_assumed"]["suffixes"]
          and all(e["verified"] in ("official", "official-partial", "secondary") and e["source"].startswith("http")
                  for e in tt["by_suffix"].values()))
    want = {"HK": (0.001, 0.001), "PA": (0.004, 0.0), "MI": (0.002, 0.0), "MC": (0.002, 0.0),
            "IR": (0.01, 0.0), "": (0.0, 0.0000206)}
    for sfx, (buy, sell) in want.items():
        check(f"transaction_tax {sfx or 'US'}: buy {buy}", near(ttr(costs, sfx, "buy"), buy, 1e-12))
        check(f"transaction_tax {sfx or 'US'}: sell {sell}", near(ttr(costs, sfx, "sell"), sell, 1e-12))
    check("transaction_tax: UK, no-tax suffixes, unknown side and an absent table give 0",
          ttr(costs, "L", "buy") == 0.0 and ttr(costs, "DE", "buy") == 0.0 and ttr(costs, "HK", "hold") == 0.0
          and ttr({}, "HK", "buy") == 0.0)
    check("stamp_duty block is untouched", costs["stamp_duty"]["rate"] == 0.005 and costs["stamp_duty"]["suffixes"] == ["L"])

    _, hk = sb.round_trip_cost("0700.HK", 5000, costs)
    _, pa = sb.round_trip_cost("SU.PA", 5000, costs)
    _, us = sb.round_trip_cost("NVDA", 5000, costs)
    _, uk = sb.round_trip_cost("BARC.L", 5000, costs, hold_ccy="GBP")
    check("round trip .HK: 0.1% each way = 0.2%", near(hk["transaction_tax"], 0.2) and hk["stamp_duty"] == 0.0)
    check("round trip .PA: 0.4% on the buy only", near(pa["transaction_tax"], 0.4))
    check("round trip US: the SEC fee on the sale, 0.002%", near(us["transaction_tax"], 0.002, 1e-3))
    check("round trip UK: SDRT as before, no transaction tax", near(uk["stamp_duty"], 0.5) and uk["transaction_tax"] == 0.0)
    c_on, _ = sb.round_trip_cost("SU.PA", 5000, costs)
    c_off, off = sb.round_trip_cost("SU.PA", 5000, costs, stamp=False)
    check("stamp=False (--no-stamp) zeroes the transaction tax", off["transaction_tax"] == 0.0 and near(c_on - c_off, 0.004))
    check("a rate not fully official is surfaced; official rates and exempt lines are not",
          "not verified" in (sb.tax_gap("ENEL.MI", costs) or "") and sb.tax_gap("0700.HK", costs) is None
          and sb.tax_gap("SU.PA", costs) is None and sb.tax_gap("ENEL.MI", costs, stamp=False) is None
          and sb.tax_gap("BARC.L", costs) is None)
    scen = [{"name": "bull", "target": 150.0, "p": .5}, {"name": "bear", "target": 90.0, "p": .5}]
    r = sb.size("ENEL.MI", 100.0, scen, 100000, costs, vol=0.30, track_n=65, skill=1.0)
    check("size(): a not-fully-official tax is a warning on the output",
          any("not verified" in w for w in r.get("warnings", [])))
    rp = sb.size("SU.PA", 100.0, scen, 100000, costs, vol=0.30, track_n=65, skill=1.0)
    check("size(): no cost warning where a statutory tax dominates (France 0.4%)", "cost_warning" not in rp)

    def fill(i, sym, side, net, ccy, exch, when="2026-03-02T10:00:00Z"):
        return {"trade_id": f"t{i}", "order_id": i, "symbol": sym, "sec_type": "STK", "currency": ccy, "side": side,
                "size": 1000, "price": net / 1000.0, "net_amount": net, "commission": 0.0, "realized_pnl": 0.0,
                "trade_time": when, "exchange": exch, "company_name": sym}
    trades = [fill(1, "700", "BUY", 1000000.0, "HKD", "SEHK"), fill(2, "700", "SELL", 2000000.0, "HKD", "SEHK"),
              fill(3, "SU", "BUY", 100000.0, "EUR", "SBF"), fill(4, "SU", "SELL", 200000.0, "EUR", "SBF"),
              fill(5, "BARC", "BUY", 4000.0, "GBP", "LSE"),
              fill(6, "NVDA", "SELL", 1000000.0, "USD", "NASDAQ", when="2027-01-05T10:00:00Z")]
    fx = lambda amt, ccy: None if amt is None else amt * {"GBP": 1.0, "HKD": 0.1, "EUR": 0.85, "USD": 0.75}[(ccy or "GBP").upper()]
    led = ts.ledger(trades, costs=costs, fx_fn=fx)
    y = led["by_year"]["2026"]
    # HK buy 100000 GBP x 0.1% + HK sell 200000 x 0.1% + PA buy 85000 x 0.4% + PA sell 0 + BARC 0 = 100 + 200 + 340
    check("ledger: transaction_tax_est_gbp = HK both legs + PA buy only", near(y["transaction_tax_est_gbp"], 640, 0.6),
          str(y["transaction_tax_est_gbp"]))
    check("ledger: UK stamp not double counted", near(y["stamp_duty_est_gbp"], 20, 0.6), str(y["stamp_duty_est_gbp"]))
    check("ledger: US SEC fee on the sale", near(led["by_year"]["2027"]["transaction_tax_est_gbp"], 15.45, 0.6),
          str(led["by_year"]["2027"]["transaction_tax_est_gbp"]))
    check("ledger: basis says the tax is an upper bound", "transaction_tax_est_gbp" in led["basis"])
    check("ledger: the tax enters the total cost", y["total_cost_est_gbp"] >= 640 + 20)


# --------------------------------------------------------------------------- ledger
def test_ledger():
    def fill(i, sym, side, size, price, net, ccy="GBP", exch="LSE", comm=3.0, pnl=0.0, when="2026-03-02T10:00:00Z", sec="STK"):
        return {"trade_id": f"t{i}", "order_id": i, "symbol": sym, "sec_type": sec, "currency": ccy, "side": side,
                "size": size, "price": price, "net_amount": net, "commission": comm, "realized_pnl": pnl,
                "trade_time": when, "exchange": exch, "company_name": sym}
    trades = [
        fill(1, "BARC", "BUY", 1000, 400.0, 4000.0),                                   # price in pence, net in pounds
        fill(2, "SGLN", "BUY", 100, 5800.0, 5800.0, exch="TRWBUKETF"),                 # ETF venue: no stamp duty
        fill(3, "NVDA", "BUY", 20, 200.0, 4000.0, ccy="USD", exch="NASDAQ", comm=1.0),
        fill(4, "BARC", "SELL", 1000, 450.0, 4500.0, pnl=494.0, when="2026-06-02T10:00:00Z"),
        fill(5, "GBP.USD", "SELL", 3077.0, 1.3, 4000.0, ccy="USD", exch="FXCONV", comm=0.0, sec="CASH"),
        fill(6, "GBP.USD", "SELL", 1e-5, 1.3, 1.3e-5, ccy="USD", exch="FXCONV", comm=0.0, sec="CASH"),   # residual
        fill(7, "NVDA", "BUY", 5, 210.0, 1050.0, ccy="USD", exch="NASDAQ", comm=1.0, when="2027-01-05T10:00:00Z"),
    ]
    fx = lambda amt, ccy: None if amt is None else amt * {"GBP": 1.0, "USD": 0.75}[(ccy or "GBP").upper()]
    led = ts.ledger(trades, nav=50000, costs=sb.load_costs(), fx_fn=fx)
    y = led["by_year"]["2026"]
    check("ledger: UK order valued from net_amount, not size x pence", y["buy_value_gbp"] == 4000 + 5800 + 3000, str(y["buy_value_gbp"]))
    check("ledger: sells", y["sell_value_gbp"] == 4500)
    check("ledger: stamp duty on the share only, not the ETF-venue fill", y["stamp_duty_est_gbp"] == 20, str(y["stamp_duty_est_gbp"]))
    check("ledger: commissions converted to GBP", near(y["commission_gbp"], round(3 + 3 + 0.75 + 3), 0.6), str(y["commission_gbp"]))
    check("ledger: one FX conversion counted, the residual ignored", y["fx_conversions"] == 1 and y["fx_cost_gbp"] == round(2 / 1.3))
    check("ledger: turnover = min(bought, sold) / NAV", near(y["turnover_pct_nav"], 9.0))
    check("ledger: total cost and its share of traded value",
          y["total_cost_est_gbp"] > y["stamp_duty_est_gbp"] and 0 < y["cost_pct_of_traded_value"] < 1)
    check("ledger: split by calendar year", set(led["by_year"]) == {"2026", "2027"} and led["by_year"]["2027"]["orders"] == 1)
    check("ledger: basis says what is estimated", "UPPER BOUND" in led["basis"] and "estimate" in led["basis"])
    led2 = ts.ledger(trades, costs=sb.load_costs(), fx_fn=lambda a, c: None if (c or "").upper() == "USD" else a)
    check("ledger: a missing FX rate is a gap, not a zero", led2["gaps"] and "USD" in led2["gaps"][0])
    orders = ts._orders(trades)
    check("orders: net_value and exchange are carried", orders[0]["net_value"] == 4000.0 and orders[0]["exchange"] == "LSE")


def test_average_cost_sell(tmp):
    """The trade statistics count a sell the broker priced at the average cost of the shares held at the result on its
    oldest shares (source: the ask to use the oldest-lot loss in the trading statistics). The connector's fills carry
    no stamp duty, which the broker's cost includes at 0.5%: 2000 bought for 20000 + 3 + 100 = 20103, 2000 more for
    8000 + 3 + 40 = 8043, 2000 sold for 10000 - 3 = 9997. Oldest: 9997 - 20103 = -10106. The broker says
    9997 - (20103 + 8043) / 2 = -4076."""
    def fill(i, side, net, day, pnl=0.0):
        return {"trade_id": f"t{i}", "order_id": i, "symbol": "EXMP", "sec_type": "STK", "currency": "GBP", "side": side,
                "size": 2000, "price": net / 20.0, "net_amount": net, "commission": 3.0, "realized_pnl": pnl,
                "trade_time": f"{day}T10:00:00Z", "exchange": "LSE", "company_name": "EXAMPLE HOLDINGS PLC"}
    path = os.path.join(tmp, "trade_history.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"trades": [fill(1, "BUY", 20000.0, "2026-03-02"), fill(2, "BUY", 8000.0, "2026-04-02"),
                              fill(3, "SELL", 10000.0, "2026-05-05", pnl=-4076.0)]}, fh)
    got = {"summary": ts.summary(path)["total_realized_pnl_gbp"],
           "symbol": ts.symbol_history(path, "EXMP")["realized_pnl_total_native"],
           "ledger": ts.ledger_from_file(path)["by_year"]["2026"]["realized_pnl_gbp"]}
    check("average-cost sell: summary, symbol and ledger give the oldest-lot loss",
          all(v == -10106 for v in got.values()), str(got))


# --------------------------------------------------------------------------- deep report
def test_deep_report():
    import deep_report as dp
    spec = {"ticker": "XMPL.DE", "title": "XMPL (Example Power)", "date": "2026-11-18", "dec_id": "DEC-20261118-100000",
            "spot": 132.0, "currency": "EUR", "hurdle": 0.12, "summary": "WAIT-FOR <=124 & then 0.8% NAV",
            "scenarios": [{"name": "bull", "p": 0.25, "target": 171.0, "note": "margins recover"},
                          {"name": "base", "p": 0.45, "target": 128.0}, {"name": "bear", "p": 0.30, "target": 87.0}],
            "levels": [{"label": "T1 <=124", "price": 124.0, "kind": "entry"}, {"label": "stop <92", "price": 92.0, "kind": "stop"}],
            "anchors": {"three-stage DCF": [118, 162], "peer multiple": [110, 141]},
            "tables": [{"title": "Ladder", "rows": [["Rung", "Price"], ["T1", "<=124"]]}],
            "sections": [{"heading": "Angle 1", "text": "Backlog & pricing <strong>"}]}
    check("deep spec validates", dp.validate_spec(spec) == [])
    ev = dp.expected_value(spec)
    # 0.25 * 171 + 0.45 * 128 + 0.30 * 87 = 126.45
    check("deep: probability-weighted value and hurdle price",
          near(ev["ev"], 126.45) and near(ev["hurdle_price"], 126.45 / 1.12) and near(ev["ev_vs_spot_pct"], 100 * (126.45 / 132 - 1)))
    check("deep: template is rejected until filled in", any("placeholders" in e for e in dp.validate_spec(dp.TEMPLATE)))
    check("deep: probabilities must sum to 1",
          any("sum to" in e for e in dp.validate_spec(dict(spec, scenarios=[{"name": "a", "p": .5, "target": 1.0}]))))
    check("deep: bad level kind and bad anchor are named",
          len(dp.validate_spec(dict(spec, levels=[{"label": "x", "price": 1.0, "kind": "buy"}], anchors={"m": [5, 1]}))) == 2)
    tmp = tempfile.mkdtemp()
    try:
        idx = pd.bdate_range("2025-01-01", periods=300)
        pd.DataFrame({"Close": [100 + i * 0.1 for i in range(300)]}, index=idx).to_csv(os.path.join(tmp, "prices.csv"))
        no_net = lambda t: (_ for _ in ()).throw(AssertionError("network must not be called"))
        out = dp.build(tmp, spec, fetch=no_net)
        want = {"charts/price_levels.png", "charts/scenarios.png", "charts/football_field.png", "XMPL_model.ipynb",
                "charts/XMPL_thesis.pdf"}
        check("deep: charts, notebook and PDF are written from the run's own prices.csv",
              set(out["written"]) == want and out["price_source"] == "prices.csv" and out["gaps"] is None, str(out))
        check("deep: outputs are non-trivial files", all(os.path.getsize(os.path.join(tmp, w)) > 1500 for w in want))
        nb = json.load(open(os.path.join(tmp, "XMPL_model.ipynb"), encoding="utf-8"))
        code = [c["source"] if isinstance(c["source"], str) else "".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]
        env = {}
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for src in code:
                exec(compile(src, "<nb>", "exec"), env)   # generated source must run as written
        check("deep: the generated notebook runs and reproduces the EV", near(env["ev"], 126.45) and "126.45" in buf.getvalue())
        check("deep: every assumption is in the first code cell", "SPOT = 132.0" in code[0] and "'bear'" in code[0] and "T1 <=124" in code[0])
        os.remove(os.path.join(tmp, "prices.csv"))
        out = dp.build(tmp, spec, pdf=False, notebook=False, fetch=lambda t: (_ for _ in ()).throw(RuntimeError("offline")))
        check("deep: a missing price series costs only the price chart",
              "charts/scenarios.png" in out["written"] and "charts/price_levels.png" not in out["written"] and out["gaps"])
        try:
            dp.build(tmp, dict(spec, spot=0))
            check("deep: an invalid spec is refused", False)
        except ValueError:
            check("deep: an invalid spec is refused", True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- FX helper
def _fx_fetch(table):
    """Injectable fetch(symbol, period): table maps symbol -> list of closes (daily from 2026-11-02)."""
    def fetch(sym, period):
        if sym not in table:
            raise ValueError(f"no data for {sym}")
        v = table[sym]
        return pd.Series(v, index=pd.date_range("2026-11-02", periods=len(v), freq="D"))
    return fetch


def test_fx_rate():
    import common as cm
    errs = []
    f = _fx_fetch({"USDGBP=X": [0.70, 0.75, 0.80]})
    check("fx_rate: latest print of the direct pair", near(cm.fx_rate("USD", "GBP", errs=errs, fetch=f), 0.80) and not errs)
    check("fx_rate: same currency is 1.0, pence is 0.01 of pounds",
          cm.fx_rate("GBP", "GBP", fetch=f) == 1.0 and near(cm.fx_rate("GBp", "GBP", fetch=f), 0.01))
    check("fx_rate: pence into USD = 0.01 x GBPUSD",
          near(cm.fx_rate("GBp", "USD", fetch=_fx_fetch({"GBPUSD=X": [1.25, 1.30]})), 0.013))
    errs = []
    kr = _fx_fetch({"KRWGBP=X": [0.000005, 0.000518, 0.000005], "GBPKRW=X": [1900.0, 1900.0, 2000.0]})
    check("fx_rate: a low-precision direct pair falls back to the inverse (KRW trap)",
          near(cm.fx_rate("KRW", "GBP", errs=errs, fetch=kr), 1 / 2000.0, 1e-12) and not errs)
    errs = []
    check("fx_rate: nothing resolves -> None and a gap message, never 0 or 1.0",
          cm.fx_rate("XXX", "GBP", errs=errs, fetch=f) is None and len(errs) == 1 and "XXX" in errs[0], str(errs))
    errs = []
    check("fx_rate: only a known-degraded direct series -> None (refused, not returned)",
          cm.fx_rate("KRW", "GBP", errs=errs, fetch=_fx_fetch({"KRWGBP=X": [0.000005, 0.000518]})) is None and errs)
    check("fx_rate: unknown currency -> None", cm.fx_rate(None, "GBP", errs=errs, fetch=f) is None)
    # The fetch stands in for yf_history, which already dates each FX row on the session it closes (INV-44).
    check("fx_rate: asof reads the row dated at or before it, with no second shift",
          near(cm.fx_rate("USD", "GBP", asof="2026-11-03", fetch=f), 0.75)
          and near(cm.fx_rate("USD", "GBP", asof="2026-11-02", fetch=f), 0.70))

    # the three ad-hoc converters now go through it
    ts._FX.clear()
    del ts._FX_ERRS[:]
    check("to_gbp: converts through fx_rate", near(ts.to_gbp(100.0, "USD", fetch=f), 80.0) and ts.to_gbp(None, "USD") is None)
    check("to_gbp: GBP and unset currency pass through", ts.to_gbp(5.0, "GBP") == 5.0 and ts.to_gbp(5.0, None) == 5.0)
    check("to_gbp: failure is None (not 0) with the reason kept", ts.to_gbp(100.0, "ZZZ", fetch=f) is None and ts._FX_ERRS)
    ts._FX.clear()
    del ts._FX_ERRS[:]

    import portfolio_opt as po
    gaps = []
    real = po.fx_rate
    try:
        po.fx_rate = lambda c, b, errs=None, **k: (errs.append(f"fx {c}->{b}: boom"), None)[1]
        check("portfolio_opt._fx_to_base: unresolvable -> None and a gap, no assumed 1.0",
              po._fx_to_base("USD", "GBP", None, gaps) is None and gaps and "boom" in gaps[0])
        check("portfolio_opt._fx_to_base: book-implied rate still wins",
              near(po._fx_to_base("USD", "GBP", {"mv_local": 1000.0, "mv_base": 750.0}, []), 0.75)
              and po._fx_to_base("GBP", "GBP", None, []) == 1.0)
    finally:
        po.fx_rate = real

    import risk_sizing as rs
    errs = []
    check("risk_sizing._fx_rate: resolves, or None + error entry",
          near(rs._fx_rate("USD", "GBP", errs, fetch=f), 0.80)
          and rs._fx_rate("USD", "ZZZ", errs, fetch=f) is None and errs)
    check("risk_sizing._fx_rate: same currency 1.0, unknown currency None",
          rs._fx_rate("GBP", "GBP") == 1.0 and rs._fx_rate(None, "GBP", []) is None)


def test_ledger_fx_gaps():
    def fill(i, sym, side, size, price, net, ccy, comm, when="2026-03-02T10:00:00Z", pnl=0.0):
        return {"trade_id": f"t{i}", "order_id": i, "symbol": sym, "sec_type": "STK", "currency": ccy, "side": side,
                "size": size, "price": price, "net_amount": net, "commission": comm, "realized_pnl": pnl,
                "trade_time": when, "exchange": "X", "company_name": sym}
    trades = [fill(1, "BARC", "BUY", 100, 400.0, 4000.0, "GBP", 3.0), fill(2, "NVDA", "BUY", 20, 200.0, 4000.0, "USD", 1.0),
              fill(3, "NVDA", "SELL", 20, 210.0, 4200.0, "USD", 1.0, when="2026-06-02T10:00:00Z", pnl=200.0)]
    led = ts.ledger(trades, nav=50000, costs=sb.load_costs(), fx_fn=lambda a, c: None if (c or "").upper() == "USD" else a)
    y = led["by_year"]["2026"]
    check("ledger gap: totals flagged incomplete with the currency named",
          led["incomplete"] is True and led["unconverted"] == ["USD"] and y["incomplete"] is True and y["unconverted"] == ["USD"])
    check("ledger gap: the unconvertible orders are excluded, not valued at zero cost",
          y["orders"] == 1 and y["buy_value_gbp"] == 4000 and y["sell_value_gbp"] == 0 and y["commission_gbp"] == 3)
    check("ledger gap: ratios that would mix partial and full figures are null",
          y["cost_pct_of_traded_value"] is None and y["cost_pct_nav"] is None and y["realized_pnl_after_est_costs_gbp"] is None)
    check("ledger gap: listed under gaps", led["gaps"] and any("USD" in g for g in led["gaps"]))
    ok = ts.ledger(trades, nav=50000, costs=sb.load_costs(), fx_fn=lambda a, c: a)
    check("ledger: complete when every rate resolves", ok["incomplete"] is False and ok["unconverted"] is None
          and ok["by_year"]["2026"]["incomplete"] is False and ok["by_year"]["2026"]["cost_pct_nav"] is not None)
    # a commission that cannot be converted is reported, not zeroed
    only_comm = ts.ledger(trades[:1], costs=sb.load_costs(), fx_fn=lambda a, c: None if a == 3.0 else a)
    check("ledger gap: an unconvertible commission flags the year", only_comm["incomplete"] is True)


# --------------------------------------------------------------------------- size_book inputs
def _scorecard(tmp, n, name="scorecard-2026-11-12.json"):
    path = os.path.join(tmp, name)
    json.dump({"aggregate": {"brier": {"n": n}}}, open(path, "w"))
    return path


def test_size_book_inputs():
    import contextlib
    import io
    tmp = tempfile.mkdtemp()
    try:
        n, src = sb.track_n_from_scorecard(_scorecard(tmp, 0))
        check("track n: read from aggregate.brier.n (0 resolved forecasts)", n == 0 and "aggregate.brier.n" in src, src)
        n40, _ = sb.track_n_from_scorecard(_scorecard(tmp, 40, "s40.json"))
        check("track n: a populated scorecard gives its n", n40 == 40)
        miss_n, miss_src = sb.track_n_from_scorecard(os.path.join(tmp, "nope.json"))
        bad = os.path.join(tmp, "bad.json")
        json.dump({"aggregate": {}}, open(bad, "w"))
        check("track n: missing file or key -> 0, and says so", miss_n == 0 and "n=0" in miss_src
              and sb.track_n_from_scorecard(bad)[0] == 0)
        check("config: default_track_n is 0", sb.load_costs()["sizing"]["default_track_n"] == 0)

        costs = sb.load_costs()
        scen = [{"name": "bull", "target": 180.0, "p": 0.6}, {"name": "base", "target": 135.0, "p": 0.3},
                {"name": "bear", "target": 85.0, "p": 0.1}]
        r0 = sb.size("ENR.DE", 120.0, scen, 90000, costs, vol=0.45)
        check("default (no track record): stated probabilities get weight 0 and the trace says so",
              r0["track_n"] == 0 and r0["stated_p_weight"] == 0.0 and "n=0" in r0["trace"][0]
              and "= 0.00)" in r0["trace"][0], r0["trace"][0])
        r40 = sb.size("ENR.DE", 120.0, scen, 90000, costs, vol=0.45, track_n=40, skill=1.0, track_source="--track-n")
        check("explicit track_n: weight n/(n+k) = 40/60 and its source", near(r40["stated_p_weight"], 40 / 60, 1e-4)
              and r40["track_n_source"] == "--track-n")
        # skill factor from the scorecard Brier interval: s = clip(1 - ci95[1] / no_skill, 0, 1)
        sk = os.path.join(tmp, "skill.json")
        json.dump({"asof": "2026-11-12", "primary_benchmark": "VWRP.L", "aggregate": {
            "brier": {"n": 30, "mean": 0.18, "ci95": [0.12, 0.20], "no_skill": 0.25},
            "passive_index_regret": {"n": 18, "mean": -2.4183, "ci95": [-7.8412, -0.3046]}}}, open(sk, "w"))
        s_val, s_src = sb.skill_from_scorecard(sk)
        check("skill: 1 - 0.20/0.25 = 0.2 from the UPPER end of the Brier interval", near(s_val, 0.2, 1e-9)
              and "ci95[1]" in s_src, str((s_val, s_src)))
        rsk = sb.size("ENR.DE", 120.0, scen, 90000, costs, vol=0.45, track_n=30, skill=s_val, skill_source=s_src)
        check("skill: stated weight = n/(n+k) x s = 30/50 x 0.2 = 0.12; keys present",
              near(rsk["stated_p_weight"], 0.12, 1e-4) and near(rsk["skill_factor"], 0.2, 1e-4)
              and rsk["skill_source"] == s_src and "s=0.20" in rsk["trace"][0])
        ru = sb.size("ENR.DE", 120.0, scen, 90000, costs, vol=0.45, track_n=30, skill=0.9, skill_source="override")
        check("skill override wins over any scorecard value", near(ru["stated_p_weight"], 0.6 * 0.9, 1e-4)
              and ru["skill_source"] == "override")
        nk = os.path.join(tmp, "noci.json")
        json.dump({"aggregate": {"brier": {"n": 5, "ci95": None, "no_skill": 0.25}}}, open(nk, "w"))
        z, zsrc = sb.skill_from_scorecard(nk)
        check("skill: missing interval -> 0", z == 0.0 and zsrc.startswith("none"), zsrc)
        z0, z0src = sb.skill_from_scorecard(_scorecard(tmp, 0, "z0.json"))
        check("skill: n = 0 -> 0 with the 'no resolved probability forecasts' source",
              z0 == 0.0 and z0src == "none: no resolved probability forecasts", z0src)
        bad_sk = os.path.join(tmp, "worse.json")
        json.dump({"aggregate": {"brier": {"n": 40, "ci95": [0.3, 0.4], "no_skill": 0.25}}}, open(bad_sk, "w"))
        check("skill: an interval above no-skill clips to 0 (many forecasts, no skill, no weight)",
              sb.skill_from_scorecard(bad_sk)[0] == 0.0)
        rno = sb.size("ENR.DE", 120.0, scen, 90000, costs, vol=0.45, track_n=40)
        check("size() without a skill factor: weight 0", rno["stated_p_weight"] == 0.0 and rno["skill_source"].startswith("none"))
        # Ask: warn when the local scorecard is older than 45 days (INV-2 item 9)
        import datetime
        today = datetime.date(2026, 12, 30)
        w_old = sb.scorecard_age_warning(sk, today)          # asof 2026-11-12 -> 48 days
        check("scorecard 48 days old warns, naming the age", w_old is not None and "48 days old" in w_old, str(w_old))
        check("scorecard 45 days old does not warn (limit is over 45)",
              sb.scorecard_age_warning(sk, datetime.date(2026, 12, 27)) is None)
        check("no scorecard -> no age warning", sb.scorecard_age_warning(os.path.join(tmp, "nope.json"), today) is None)
        hl = sb.scorecard_headline(sk)
        check("headline: one plain sentence from the scorecard", hl == (
            "Committee record to 2026-11-12: fresh-capital calls -2.4% vs VWRP.L (n=18, 95% CI -7.8 to -0.3); "
            "probability forecasts resolved: 30."), hl)
        check("headline: missing keys are omitted; empty scorecard -> None",
              sb.scorecard_headline(bad_sk) == "Committee record: probability forecasts resolved: 40."
              and sb.scorecard_headline(os.path.join(tmp, "nope.json")) is None)
        check("no record -> a lower edge than a tested forecaster for a bullish tree", r0["edge_pct"] < r40["edge_pct"])

        rv = sb.size("ENR.DE", 120.0, scen, 90000, costs, vol=0.45, track_n=40, skill=1.0)
        rn = sb.size("ENR.DE", 120.0, scen, 90000, costs, vol=None, track_n=40, skill=1.0)
        check("ES cap applied when vol is known", rv["es_cap"]["applied"] is True and rv["es_cap"]["cap_pct_nav"] > 0
              and "warnings" not in rv and any("expected-shortfall" in k for k in rv["caps_pct_nav"]))
        check("ES cap absent: said so, with a top-level warning",
              rn["es_cap"] == {"applied": False, "reason": "no volatility input"} and rn["warnings"]
              and not any("expected-shortfall" in k for k in rn["caps_pct_nav"]))

        check("vol_from_risk: larger of the % fields as a fraction",
              sb.vol_from_risk({"vol_ann_pct": 41.5, "vol_ann_63d_pct": 38.2})[0] == 0.415
              and sb.vol_from_risk({"vol_ann_63d_pct": 30.0})[0] == 0.30
              and sb.vol_from_risk({"vol": 0.4})[0] == 0.4 and sb.vol_from_risk({"x": 1}) == (None, None)
              and sb.vol_from_risk(None) == (None, None))
        check("yield_from_dividend: nested or flat yield_pct", near(sb.yield_from_dividend({"dividend": {"yield_pct": 0.32}})[0], 0.0032)
              and near(sb.yield_from_dividend({"yield_pct": 2.0})[0], 0.02) and sb.yield_from_dividend({"dividend": {}}) == (None, None))

        # CLI with --run-dir: inputs read from the run folder, explicit arguments win
        run = os.path.join(tmp, "run")
        os.makedirs(run)
        json.dump({"vol_ann_pct": 41.5, "vol_ann_63d_pct": 38.2}, open(os.path.join(run, "risk.json"), "w"))
        json.dump({"dividend": {"yield_pct": 2.0}}, open(os.path.join(run, "dividend.json"), "w"))
        json.dump({"nav": 80000.0, "cash": 20000.0, "snapshot": FRESH_SNAP, "rows": []}, open(os.path.join(run, "portfolio_context.json"), "w"))
        sc = _scorecard(tmp, 0)

        def cli(*extra):
            argv = sys.argv
            sys.argv = ["size_book.py", "NVDA", "--price", "100", "--scenarios",
                        "bull 160 (0.5) | bear 80 (0.5) USD", "--scorecard", sc, *extra]
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    sb.main()
            finally:
                sys.argv = argv
            return json.loads(buf.getvalue())
        a = cli("--run-dir", run)
        inp = a["inputs"]
        check("run-dir: vol, dividend yield and NAV/book all read from the folder",
              a["es_cap"]["applied"] is True and near(a["es_cap"]["vol_ann"], 0.415, 1e-6)
              and "risk.json" in inp["vol"] and "dividend.json" in inp["div_yield"]
              and "portfolio_context.json" in inp["nav"] and "portfolio_context.json" in inp["book"], str(inp))
        check("run-dir: the track record source is recorded", "aggregate.brier.n" in inp["track_n"] and a["stated_p_weight"] == 0.0)
        b = cli("--run-dir", run, "--vol", "0.20", "--div-yield", "0.0", "--nav", "50000")
        check("explicit --vol / --div-yield / --nav win over the run folder",
              near(b["es_cap"]["vol_ann"], 0.20) and b["inputs"]["vol"] == "--vol" and b["inputs"]["div_yield"] == "--div-yield"
              and b["inputs"]["nav"] == "--nav")
        c = cli("--nav", "50000")
        check("no vol source: es_cap not applied, top-level warning, input says missing",
              c["es_cap"]["applied"] is False and c["warnings"] and "missing" in c["inputs"]["vol"]
              and "default 0" in c["inputs"]["div_yield"])
        e = cli("--nav", "50000")
        check("no book: inputs.book is 'none' and it still sizes", e["inputs"]["book"] == "none" and e["size_pct_nav"] > 0)
        json.dump({"nav": 80000.0, "cash": 20000.0, "rows": []}, open(os.path.join(run, "portfolio_context.json"), "w"))
        g = cli("--run-dir", run)
        check("CLI: a run-dir book without a snapshot block is refused (exit 0 JSON, null size)",
              g["size_pct_nav"] is None and g["refused"] and g["inputs"]["book"])
        g2 = cli("--run-dir", run, "--allow-stale-book")
        check("CLI: --allow-stale-book sizes and carries the warning", g2["size_pct_nav"] > 0
              and g2["allow_stale_book"] is True and g2["snapshot_warning"])
        d = cli("--nav", "50000", "--track-n", "30", "--skill", "1")
        check("--track-n overrides the scorecard", d["track_n"] == 30 and d["track_n_source"] == "--track-n"
              and near(d["stated_p_weight"], 30 / 50, 1e-4))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_size_book_forward_slash_paths():
    """size_book JSON inputs name paths with forward slashes, so the output reads the same on
    Windows and POSIX."""
    import contextlib
    import io
    tmp = tempfile.mkdtemp()
    cwd = os.getcwd()
    try:
        run = os.path.join(tmp, "run")
        scores = os.path.join(tmp, "scores")
        os.makedirs(run)
        os.makedirs(scores)
        json.dump({"vol_ann_pct": 41.5}, open(os.path.join(run, "risk.json"), "w"))
        json.dump({"dividend": {"yield_pct": 2.0}}, open(os.path.join(run, "dividend.json"), "w"))
        json.dump({"nav": 80000.0, "cash": 20000.0, "snapshot": FRESH_SNAP, "rows": []},
                  open(os.path.join(run, "portfolio_context.json"), "w"))
        sc = _scorecard(scores, 0)
        os.chdir(tmp)

        def cli(*extra):
            argv = sys.argv
            sys.argv = ["size_book.py", "NVDA", "--price", "100", "--scenarios",
                        "bull 160 (0.5) | bear 80 (0.5) USD", "--scorecard",
                        os.path.join("scores", os.path.basename(sc)), *extra]
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    sb.main()
            finally:
                sys.argv = argv
            return json.loads(buf.getvalue())

        inp = cli("--run-dir", "run")["inputs"]
        check("size_book: run-dir paths in inputs use forward slashes",
              inp["book"] == "run/portfolio_context.json"
              and inp["nav"] == "nav in run/portfolio_context.json"
              and inp["vol"].startswith("run/risk.json ")
              and inp["div_yield"].startswith("run/dividend.json "), str(inp))
        check("size_book: --book and scorecard paths in inputs use forward slashes",
              cli("--book", os.path.join("run", "portfolio_context.json"))["inputs"]["book"]
              == "--book run/portfolio_context.json"
              and inp["track_n"].startswith("scores/scorecard-2026-11-12.json")
              and "\\" not in json.dumps(inp), str(inp))
    finally:
        os.chdir(cwd)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_deep_report()
    test_peers()
    test_pack_status()
    test_staleness()
    test_price_stats_history()
    test_filing_facts()
    test_provenance()
    test_size_book()
    test_snapshot_block()
    test_ledger()
    test_transaction_tax()
    with tempfile.TemporaryDirectory() as folder:
        test_average_cost_sell(folder)
    test_fx_rate()
    test_ledger_fx_gaps()
    test_size_book_inputs()
    test_size_book_forward_slash_paths()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
