#!/usr/bin/env python3
"""Insider classification in tools/edgar_filings.py: Form 4 transaction codes, filer relationship, and issuers
that file no Form 4. Offline: fixture filings under tests/fixtures/edgar, network calls stubbed."""
import json
import os
import shutil
import sys
import tempfile

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import digest  # noqa: E402
import edgar_filings as ef  # noqa: E402
import pack_validate as pv  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures", "edgar")
TODAY = "2026-12-11"
FAILURES = []


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"  -- {detail}"))
    if not ok:
        FAILURES.append(name)


def fx(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return fh.read()


def form4(name, cik=1234):
    return ef.parse_form4(fx(name), cik)


def stub(cik=None, sub=None, yahoo=None, cik_error=False, text_error=False):
    """Replace the network seams of edgar_filings; returns a restore function."""
    saved = {k: getattr(ef, k) for k in ("_cik_for", "_edgar_get", "_edgar_get_text", "_yahoo_insiders")}

    def _cik(_t):
        if cik_error:
            raise OSError("EDGAR unreachable")
        return cik

    def _text(url, ttl=None):
        if text_error:
            raise OSError("EDGAR unreachable")
        return fx(url.rsplit("/", 1)[-1])

    ef._cik_for = _cik
    ef._edgar_get = lambda url, ttl=None: sub
    ef._edgar_get_text = _text
    ef._yahoo_insiders = lambda _t: pd.read_csv(os.path.join(FIX, yahoo)) if yahoo else None

    def restore():
        for k, v in saved.items():
            setattr(ef, k, v)
    return restore


def run(ticker, **kw):
    restore = stub(**kw)
    try:
        return ef.insiders(ticker, today=TODAY)
    finally:
        restore()


def test_form4_classes():
    """One fixture filing per class."""
    cls = lambda name: [ef.classify(r) for r in form4(name)]  # noqa: E731
    check("P by an officer is open_market_buy", cls("form4_p_officer.xml") == ["open_market_buy"])
    check("P by a director is open_market_buy", cls("form4_p_director.xml") == ["open_market_buy"])
    check("relationship flag 'true' reads like '1'", cls("form4_p_cfo.xml") == ["open_market_buy"])
    check("S by an officer is open_market_sell", cls("form4_s_officer.xml") == ["open_market_sell"])
    check("A (stock and option grant) is grant_award", cls("form4_a_grant.xml") == ["grant_award", "grant_award"])
    check("P with a dividend-reinvestment footnote is plan_purchase", cls("form4_p_drip.xml") == ["plan_purchase"])
    check("P on a 10b5-1 filing (aff10b5One) is plan_purchase", cls("form4_p_10b5_1.xml") == ["plan_purchase"])
    m = form4("form4_m_exercise.xml")
    check("M is option_exercise, its derivative mirror is dropped, F is other",
          [ef.classify(r) for r in m] == ["option_exercise", "other"] and not any(r["derivative"] for r in m),
          str([(r["code"], r["derivative"]) for r in m]))
    check("P by a 10% owner (no officer / director role) is holder_transaction",
          cls("form4_p_ten_pct.xml") == ["holder_transaction"])
    check("a Form 4 about another issuer is ignored", form4("form4_other_issuer.xml") == [])
    r = form4("form4_p_officer.xml")[0]
    check("parsed fields: date, name, title, value", (r["date"], r["insider"], r["title"], r["value"])
          == ("2026-11-02", "Doe Jane", "Chief Executive Officer", 500000.0), str(r))


def test_filer_status():
    dom, fpi = json.loads(fx("submissions_domestic.json")), json.loads(fx("submissions_fpi.json"))
    check("10-K / 10-Q filer files Form 4", ef.filer_status(dom) == "form4_filer")
    check("20-F / 6-K filer is a foreign private issuer, even with a Form 4 it filed as a holder elsewhere",
          ef.filer_status(fpi) == "foreign_private_issuer")
    check("an empty feed is unknown", ef.filer_status({}) == "unknown")
    h = ef.holder_filings(dom, TODAY)
    check("13D / 13G in the last 12 months are counted as holder filings",
          h["count_12m"] == 2 and {x["form"] for x in h["latest"]} == {"SCHEDULE 13D", "SC 13G"}, str(h))
    check("a 13G older than 12 months is left out", ef.holder_filings(fpi, TODAY)["count_12m"] == 1)


def test_rio_l_style_not_available():
    """The RIO.L misread: institutional substantial-holding notices and PDMR share-plan purchases in a non-Form-4
    issuer's feed made 'clustered insider buying'."""
    df = pd.read_csv(os.path.join(FIX, "yahoo_rio_l_style.csv"))
    feb = df[df["Start Date"].between("2026-02-01", "2026-03-03") & df["Text"].fillna("").str.contains("Bought")]
    check("fixture: the February burst has >= 3 distinct 'Bought' filers (what the old classifier clustered)",
          feb["Insider"].nunique() >= 3, str(feb["Insider"].unique()))
    out = run("RIO.L", cik=None, yahoo="yahoo_rio_l_style.csv")
    check("RIO.L-style: no Form 4 -> insider buying not available",
          out["form4_status"] == "not_us_filer" and out["insider_buying"] == "not available", str(out))
    check("RIO.L-style: no 'clustered insider buying', no clusters, no cluster flag",
          "clustered insider buying" not in out["read"] and out["buy_clusters_12m"] == [] and out["cluster_flag"] is None,
          out["read"])
    check("RIO.L-style: no buy / sell windows are inferred", "window_6m" not in out and "window_12m" not in out)
    u = out["uncoded_notices_12m"]
    check("RIO.L-style: uncoded notices counted apart, institutions apart from people",
          u["rows_12m"] == len(df) and u["entity_names"] == 10 and u["person_names"] == 4
          and "Northern Pension Fund" in u["entity_names_sample"] and "Example Mining Plc" in u["entity_names_sample"],
          json.dumps(u))
    check("RIO.L-style digest label", out["label"] == "insider buying not available")
    down = run("RIO.L", cik_error=True, yahoo="yahoo_rio_l_style.csv")
    check("EDGAR unreachable: notice-worded rows carry no Form 4 code, still not available",
          down["form4_status"] == "unknown" and down["insider_buying"] == "not available"
          and "clustered" not in down["read"] and any("edgar_cik" in g for g in down.get("gaps", [])), str(down))


def test_foreign_private_issuer():
    out = run("RIO", cik=1234567, sub=json.loads(fx("submissions_fpi.json")), yahoo="yahoo_rio_l_style.csv")
    check("FPI (20-F / 6-K): insider buying not available, never inferred",
          out["form4_status"] == "foreign_private_issuer" and out["insider_buying"] == "not available"
          and "files no Form 4" in out["read"] and out["cluster_flag"] is None, str(out))
    check("FPI: 13D / 13G holder filings reported separately", out["holder_filings_12m"]["count_12m"] == 1)


def test_form4_filer_cluster():
    """True open-market buys by three officers / directors within 30 days still make a cluster; the plan, 10b5-1,
    10%-owner, grant, exercise and other-issuer filings around them do not count."""
    out = run("EXMP", cik=1234, sub=json.loads(fx("submissions_domestic.json")), yahoo="yahoo_rio_l_style.csv")
    check("Form 4 filer read from the Form 4 XML", out["source"] == "sec_form4" and out["form4_filings_read"] == 10,
          str({k: out.get(k) for k in ("source", "form4_filings_read", "gaps")}))
    check("three insiders' open-market buys -> clustered insider buying",
          out["read"].startswith("clustered insider buying") and out["label"] == "clustered insider buying"
          and out["cluster_flag"] is True, out["read"])
    c = out["buy_clusters_12m"]
    check("the cluster names only the three officers / directors",
          len(c) == 1 and c[0]["insiders"] == ["Doe Jane", "Poe Alex", "Roe Richard"] and c[0]["window_start"] == "2026-11-02",
          str(c))
    w = out["window_12m"]
    check("12m window: 3 buys (2 officers, 1 director) and 1 sale",
          (w["buy_count"], w["officer_buys"], w["director_buys"], w["sell_count"]) == (3, 2, 1, 1), str(w))
    k = {c: v["count"] for c, v in out["by_class_12m"].items()}
    check("classes counted apart", k == {"open_market_buy": 3, "open_market_sell": 1, "grant_award": 2,
                                          "plan_purchase": 2, "option_exercise": 1, "holder_transaction": 1,
                                          "other": 1}, str(k))
    check("13D / 13G filings counted apart", out["holder_filings_12m"]["count_12m"] == 2)


def test_no_cluster_without_true_buys():
    """The same filer with only plan purchases, grants and a 10% owner's buy: no insider buying at all."""
    keep = ("form4_p_drip.xml", "form4_p_10b5_1.xml", "form4_p_ten_pct.xml", "form4_a_grant.xml", "form4_m_exercise.xml")
    sub = json.loads(fx("submissions_domestic.json"))
    rec = sub["filings"]["recent"]
    idx = [i for i, d in enumerate(rec["primaryDocument"]) if d.rsplit("/", 1)[-1] in keep or not d.endswith(".xml")]
    sub["filings"]["recent"] = {k: [v[i] for i in idx] for k, v in rec.items()}
    out = run("EXMP", cik=1234, sub=sub)
    check("plan / 10b5-1 / 10%-owner / grant / exercise only -> no insider buying",
          out["window_12m"]["buy_count"] == 0 and out["cluster_flag"] is False
          and out["label"] == "no open-market insider purchases or sales in 6m", str(out["window_12m"]))


def test_yahoo_fallback():
    """EDGAR documents unreadable: Yahoo's Form 4 wording is coded; plan purchases cannot be separated there."""
    out = run("EXMP", cik=1234, sub=json.loads(fx("submissions_domestic.json")), yahoo="yahoo_form4_style.csv",
              text_error=True)
    check("fallback source named, gap recorded", out["source"] == "yahoo_form4_text"
          and any("sec_form4" in g for g in out.get("gaps", [])), str(out.get("gaps")))
    k = {c: v["count"] for c, v in out["by_class_12m"].items()}
    check("fallback: Purchase rows by officers / directors count, the 10% owner's does not",
          k["open_market_buy"] == 3 and k["holder_transaction"] == 1 and k["grant_award"] == 1
          and k["option_exercise"] == 1 and k["open_market_sell"] == 1, str(k))
    check("fallback: still a true cluster", out["label"] == "clustered insider buying")
    check("fallback note says plan purchases cannot be separated", "cannot be separated" in out["note"])
    rows = ef.yahoo_form4_rows(pd.read_csv(os.path.join(FIX, "yahoo_rio_l_style.csv")))
    check("notice wording (Bought / Sold / Increase) maps to no Form 4 code", not any(r["code"] for r in rows))


def write_run(edgar):
    tmp = tempfile.mkdtemp()
    rd = os.path.join(tmp, "2026-12-09-RIO.L")
    os.makedirs(rd)
    with open(os.path.join(rd, "data_pack.json"), "w", encoding="utf-8") as fh:
        json.dump({"quote": {"ticker": "RIO.L", "name": "Example Mining"}}, fh)
    with open(os.path.join(rd, "edgar.json"), "w", encoding="utf-8") as fh:
        json.dump(edgar, fh)
    return tmp, rd


LEGACY = {"ticker": "RIO.L", "insiders": {
    "ticker": "RIO.L", "window_12m": {"buy_count": 50, "sell_count": 18, "net_value": -29647849.0},
    "buy_clusters_12m": [{"window_start": "2026-02-02", "distinct_buyers": 10}], "cluster_flag": True,
    "read": "clustered insider buying (strong bullish per Lakonishok-Lee)"}}


def test_validator_and_digest():
    tmp, rd = write_run(LEGACY)
    try:
        items = pv.check_insiders(rd)
        check("validator: a pre-Form-4 'clustered insider buying' edgar.json is an error",
              len(items) == 1 and items[0]["severity"] == "error" and items[0]["field"] == "edgar.json:insiders"
              and items[0]["check"].startswith("insider_label"), str(items))
        pv.write(rd, pv.validate(rd))
        text = digest.build(rd, write=False)["text"]
        check("digest: the legacy label is quarantined, its counts not shown",
              "QUARANTINED (insider_label)" in text and "ERROR `edgar.json:insiders`" in text
              and "clustered insider buying" not in text, text[:1500])
    finally:
        shutil.rmtree(tmp)
    sell = json.loads(json.dumps(LEGACY))
    sell["insiders"].update(read="net insider selling (weakly informative — routine diversification dominates)",
                            cluster_flag=False)
    tmp, rd = write_run(sell)
    try:
        check("validator: a legacy selling read is a warning", [i["severity"] for i in pv.check_insiders(rd)] == ["warn"])
    finally:
        shutil.rmtree(tmp)
    new = {"ticker": "RIO.L", "insiders": run("RIO.L", cik=None, yahoo="yahoo_rio_l_style.csv")}
    tmp, rd = write_run(new)
    try:
        check("validator: a Form-4-coded edgar.json passes", pv.check_insiders(rd) == [])
        pv.write(rd, pv.validate(rd))
        text = digest.build(rd, write=False)["text"]
        check("digest: shows the corrected label", "Insider read insider buying not available [F-" in text
              and "Form 4 status not_us_filer" in text and "clustered insider buying" not in text, text[:2000])
    finally:
        shutil.rmtree(tmp)
    check("validator: no edgar.json, no item", pv.check_insiders(tempfile.gettempdir() + "/no-such-run") == [])


if __name__ == "__main__":
    test_form4_classes()
    test_filer_status()
    test_rio_l_style_not_available()
    test_foreign_private_issuer()
    test_form4_filer_cluster()
    test_no_cluster_without_true_buys()
    test_yahoo_fallback()
    test_validator_and_digest()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
