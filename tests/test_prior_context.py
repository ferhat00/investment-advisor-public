"""Offline tests for tools/prior_context.py (prior decisions/runs feed).

No network: decisions/theses are temp trees; prices come from served_prices.served_by_yahoo or a stand-in fetch.
Run: python tests/test_prior_context.py
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import pandas as pd

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import prior_context as pc  # noqa: E402
import entities as ent  # noqa: E402
from served_prices import served_by_yahoo  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def entry(dec_id, date, ticker="XMPL.DE", ref="131.60 EUR", stance="WAIT-FOR 0% now", review_by="2027-02-26",
          outcome="open", v2=(), context="z", typ="thesis"):
    lines = [f"### {dec_id} — {date} — Test entry ({typ})", f"- Ticker(s): {ticker}",
             f"- Ref-price: {ref}", f"- Stance: {stance}", f"- Review-by: {review_by}", *v2,
             "- Decision:", "  - **Call:** x", "- Rationale:", "  - y",
             f"- Context: {context}", "- Agents/Tools: n/a", "- Kill / invalidation: free text",
             f"- Outcome: {outcome}", "- Link: theses/x/THESIS.md", ""]
    return "\n".join(lines)


def tree(entries, legacy="", runs=()):
    tmp = tempfile.mkdtemp()
    ddir, theses = os.path.join(tmp, "decisions"), os.path.join(tmp, "theses")
    os.makedirs(ddir)
    os.makedirs(theses)
    for dec_id, text in entries:
        with open(os.path.join(ddir, dec_id + ".md"), "w", encoding="utf-8") as f:
            f.write(text)
    log = os.path.join(tmp, "DECISION_LOG.md")
    with open(log, "w", encoding="utf-8") as f:
        f.write("# Log\n\n" + legacy)
    for r in runs:
        os.makedirs(os.path.join(theses, r))
    return tmp, ddir, log, theses


def run(tmp_parts, ticker="XMPL", **kw):
    _, ddir, log, theses = tmp_parts
    kw.setdefault("asof", "2026-11-12")
    kw.setdefault("prices", False)
    return pc.prior_context(ticker, ddir=ddir, log=log, theses=theses, **kw)


def test_names():
    yes = [("XMPL", "XMPL.DE"), ("xmpl", "XMPL.DE"), ("3750HK", "3750.HK"), ("3750", "3750.HK"),
           ("0700.HK", "700.HK"), ("BRK-B", "brk-b"), ("XMPL.DE", "XMPL")]
    no = [("BOOK", "BOOK"), ("NVDA", "NVDL"), ("BRK-B", "BRK-A"), ("XMPL", "XMPLG"), ("", "XMPL"),
          ("BOOK", "BOOK.L")]
    for a, b in yes:
        check(f"same_name({a!r},{b!r})", pc.same_name(a, b))
    for a, b in no:
        check(f"not same_name({a!r},{b!r})", not pc.same_name(a, b))
    check("ticker_root table", pc.ticker_root("XMPL.DE") == "XMPL" and pc.ticker_root("3750HK") == "3750"
          and pc.ticker_root("BRK-B") == "BRK-B" and pc.ticker_root(None) == "")
    for f, t, ok in [("2026-11-10-XMPL", "XMPL", True), ("2026-07-20-XMPL-Grok", "XMPL", True),
                     ("2026-07-20-XMPL-1430", "XMPL", True), ("2026-07-20-XMPL-FULL", "XMPL", True),
                     ("2026-07-20-XMPL.DE", "XMPL", True), ("2026-07-20-XMPL-SCAN", "XMPL", True),
                     ("2026-07-20-NVDL", "NVDA", False), ("2026-07-20-BRK-B", "BRK", False),
                     ("2099-07-20-PORTFOLIO", "BOOK", False)]:
        check(f"run_matches {f} vs {t}", pc.run_matches(f, t) == ok)


def test_ordering_and_truncation():
    ents = [("DEC-20261001-100000", entry("DEC-20261001-100000", "2026-10-01")),
            ("DEC-20261101-100000", entry("DEC-20261101-100000", "2026-11-01", ticker="XMPL")),
            ("DEC-20260901-100000", entry("DEC-20260901-100000", "2026-09-01", ticker="NVDA")),
            ("DEC-20260801-100000", entry("DEC-20260801-100000", "2026-08-01", ticker="BOOK, XMPL.DE")),
            ("DEC-20260701-100000", entry("DEC-20260701-100000", "2026-07-01", ticker="BOOK"))]
    t = tree(ents)
    r = run(t)
    ids = [d["id"] for d in r["decisions"]]
    check("newest first, only XMPL (BOOK-only/NVDA excluded)",
          ids == ["DEC-20261101-100000", "DEC-20261001-100000", "DEC-20260801-100000"], str(ids))
    r2 = run(t, max_n=2)
    check("--max truncates + reports", len(r2["decisions"]) == 2 and r2["truncated"] == 1)
    check("fields", r["decisions"][0]["stance"] == "WAIT-FOR" and r["decisions"][0]["ref_price"] == 131.60
          and r["decisions"][0]["ref_ccy"] == "EUR" and r["decisions"][0]["type"] == "thesis")
    check("summary", r["summary"].startswith("3 prior decisions (latest DEC-20261101-100000 WAIT-FOR at 131.6 EUR"),
          r["summary"])
    # a legacy entry's coined stance word is given as the token it stands for, beside the line as written
    # (source: the ask to read these words in every reader as the scorer does)
    lt = tree([], legacy=entry("DEC-972", "2026-08-12", ticker="1024.HK", stance="**STAGED BUY** (nothing sent)"))
    d = run(lt, ticker="1024.HK")["decisions"][0]
    rel = run(lt, ticker="BABA")["related"][0]
    check("legacy STAGED BUY is given as a BUY, for the name and for a related one",
          (d["stance"], d["stance_text"], rel["stance"]) == ("BUY", "**STAGED BUY** (nothing sent)", "BUY"),
          str((d["stance"], rel)))
    shutil.rmtree(lt[0])
    r3 = run(t, asof="2026-09-15")
    check("--asof excludes later entries", [d["id"] for d in r3["decisions"]] ==
          ["DEC-20260801-100000"])
    shutil.rmtree(t[0])


def test_ref_price_reads_past_date_and_bare_code():
    # Bug fix: a run on the first name was shown the prior entry at 2026 HKD, the year in its Ref-price.
    t = tree([("DEC-20261105-090009", entry(
        "DEC-20261105-090009", "2026-11-05", ticker="0005.HK, 0941.HK, 0388.HK",
        ref="HK closes 2026-11-05 (0005 HK$141.1, 0941 HK$81.30, 0388 HK$394.6)", stance="WAIT-FOR"))])
    d = run(t, "0005.HK")["decisions"][0]
    check("ref price past the date and the bare code", d["ref_price"] == 141.1 and d["ref_ccy"] == "HKD",
          f"-> {d['ref_price']} {d['ref_ccy']}")
    shutil.rmtree(t[0])


def test_ref_prices_for_hong_kong_basket():
    # The price labels are not in Ticker(s) order, and one ticker has no price.
    dec_id = "DEC-20261105-090009"
    t = tree([(dec_id, entry(dec_id, "2026-11-05", ticker="0005.HK, 0388.HK, 0883.HK, 0941.HK",
                             ref="HK closes 2026-11-05 (0005 HK$141.1, 0941 HK$81.30, 0388 HK$394.6)"))])
    try:
        for ticker, price in [("0941.HK", 81.3), ("0388.HK", 394.6)]:
            d = run(t, ticker)["decisions"][0]
            check(f"{ticker} has its own HKD quote", (d["ref_price"], d["ref_ccy"]) == (price, "HKD"),
                  f"-> {d['ref_price']} {d['ref_ccy']}")
        # HK$89.43 is 10% above the HK$81.30 call price.
        asof = "2026-12-31"
        with served_by_yahoo({"0941.HK": pd.Series([89.43], index=pd.to_datetime([asof]))}):
            r = run(t, "0941.HK", asof=asof, prices=True)
            unpriced = run(t, "0883.HK", asof=asof, prices=True)["decisions"][0]
        check("0941.HK move from HK$81.30", r["decisions"][0]["move_since_pct"] == 10.0,
              str(r["decisions"][0]["move_since_pct"]))
        check("0941.HK summary uses its own price", "WAIT-FOR at 81.3 HKD" in r["summary"], r["summary"])
        check("a listed ticker with no quote does not inherit another's price or move",
              (unpriced["ref_price"], unpriced["ref_ccy"], unpriced["move_since_pct"]) == (None, None, None))
    finally:
        shutil.rmtree(t[0])


def test_ref_prices_for_separate_listings():
    # A run on the US line should get its own price even when the LSE line is listed first.
    asof = "2026-08-05"
    dual, london = "DEC-20260805-120000", "DEC-20260805-110000"
    t = tree([(dual, entry(dual, asof, ticker="AZN.L / AZN / SHEL.L", ref="10,526p GBX (AZN.L) / US$154.18")),
              (london, entry(london, asof, ticker="AZN.L", ref="10,526p GBX"))])

    day = pd.to_datetime([asof])
    closes = {"AZN": pd.Series([154.18], index=day), "AZN.L": pd.Series([10526.0], index=day)}

    try:
        with served_by_yahoo(closes, units={"AZN.L": "GBp"}):
            d, lse = run(t, "AZN", asof=asof, prices=True)["decisions"]
        check("US listing takes the USD quote, not the London price",
              (d["ref_price"], d["ref_ccy"], d["move_since_pct"]) == (154.18, "USD", 0.0), str(d))
        check("earlier London call still uses the London close",
              (lse["ref_price"], lse["ref_ccy"], lse["move_since_pct"]) == (10526.0, "GBX", 0.0), str(lse))
        d = run(t, "AZN.L", asof=asof)["decisions"][0]
        check("parenthesized listing gets its own pence price", (d["ref_price"], d["ref_ccy"]) == (10526.0, "GBX"),
              str(d))
    finally:
        shutil.rmtree(t[0])


def test_single_ticker_ref_prices_after_fx_context():
    """A leading FX rate masked the instrument quote in prior context with prices disabled."""
    day = "2026-12-03"
    legacy = "\n".join(entry(dec_id, day, ticker=ticker, ref=ref, typ="note") for dec_id, ticker, ref in (
        ("DEC-991", "LJPY.L", "USD/JPY **157.692** (FX close); LJPY.L $22.635"),
        ("DEC-992", "SGLN", "USD/JPY 157.692 · £66.43"),
        ("DEC-993", "LJPY.L", "USD/JPY 157.692 (FX close); LJPY fair value estimate 23"),
        ("DEC-994", "JPY=X", "USD/JPY 157.692 (FX close)"),
    ))
    t = tree([], legacy=legacy)
    try:
        yen = {d["id"]: d for d in run(t, "LJPY.L", asof=day)["decisions"]}
        gold, = run(t, "SGLN", asof=day)["decisions"]
        fx, = run(t, "JPY=X", asof=day)["decisions"]
        got = [(d["ref_price"], d["ref_ccy"]) for d in (yen["DEC-991"], gold, yen["DEC-993"], fx)]
        check("skip FX context before prices; do not invent a quote or discard the FX pair's own rate",
              got == [(22.635, "USD"), (66.43, "GBP"), (None, None), (157.692, "JPY")], str(got))
    finally:
        shutil.rmtree(t[0])


def test_overdue_triggers_chain():
    trig = ["- Trigger: XMPL.DE close <= 124 EUR -> BUY", "- Trigger: event: Q1 orders >= 4bn EUR",
            "- Kill: XMPL.DE weekly-close < 92 EUR"]
    ents = [("DEC-20260901-100000", entry("DEC-20260901-100000", "2026-09-01", review_by="2026-10-01",
                                          v2=trig, outcome="superseded:DEC-20261001-100000 by retest")),
            ("DEC-20261001-100000", entry("DEC-20261001-100000", "2026-10-01", review_by="2026-11-01",
                                          v2=trig + ["- Horizon-days: 365", "- Run-mode: committee"],
                                          context="Re-opens DEC-20260901-100000 (WAIT-FOR).")),
            ("DEC-20260801-100000", entry("DEC-20260801-100000", "2026-08-01", review_by="2026-09-01",
                                          v2=trig, outcome="killed — stop hit")),
            ("DEC-20261105-100000", entry("DEC-20261105-100000", "2026-11-05", review_by="2027-01-01"))]
    t = tree(ents)
    r = run(t)
    by = {d["id"]: d for d in r["decisions"]}
    check("overdue = open and review_by < asof", by["DEC-20261001-100000"]["overdue"]
          and not by["DEC-20261105-100000"]["overdue"])
    check("closed entry never overdue", not by["DEC-20260801-100000"]["overdue"]
          and by["DEC-20260801-100000"]["outcome_state"] == "killed")
    check("superseded entry not open/overdue", not by["DEC-20260901-100000"]["overdue"]
          and by["DEC-20260901-100000"]["outcome_state"] == "superseded")
    check("v2 fields", by["DEC-20261001-100000"]["horizon_days"] == 365
          and by["DEC-20261001-100000"]["run_mode"] == "committee"
          and by["DEC-20261001-100000"]["triggers"][1] == "event: Q1 orders >= 4bn EUR"
          and by["DEC-20261001-100000"]["kills"] == ["XMPL.DE weekly-close < 92 EUR"])
    check("open triggers/kills only from open entries",
          {x["id"] for x in r["open_triggers"]} == {"DEC-20261001-100000"} and len(r["open_triggers"]) == 2
          and [x["id"] for x in r["open_kills"]] == ["DEC-20261001-100000"], str(r["open_triggers"]))
    ch = {c["id"]: c for c in r["chain"]}
    check("chain oldest->newest", [c["id"] for c in r["chain"]] ==
          ["DEC-20260801-100000", "DEC-20260901-100000", "DEC-20261001-100000", "DEC-20261105-100000"])
    check("chain: outcome supersede link", ch["DEC-20260901-100000"]["supersedes"] == [] and
          "DEC-20260901-100000" in ch["DEC-20261001-100000"]["supersedes"])
    check("chain: text link", ch["DEC-20261001-100000"]["basis"] == ["outcome", "text"], str(ch))
    check("summary counts open triggers", "2 open triggers" in r["summary"], r["summary"])
    shutil.rmtree(t[0])


def test_runs():
    runs = ["2026-11-10-XMPL", "2026-07-20-XMPL", "2026-07-20-XMPL-Grok", "2026-07-20-XMPL-1430",
            "2026-07-20-NVDL", "2099-06-01-PORTFOLIO", "2026-12-30-XMPL"]
    t = tree([], runs=runs)
    thesis = os.path.join(t[3], "2026-07-20-XMPL")
    with open(os.path.join(thesis, "THESIS.md"), "w", encoding="utf-8") as f:
        f.write("## CIO hard call\n> **HOLD 40 sh; add 133-139.** Conviction 6/10\n")
    with open(os.path.join(t[3], "2026-07-20-XMPL-Grok", "run_manifest.json"), "w") as f:
        json.dump({"schema": 1, "mode": "simulated"}, f)
    r = run(t)
    fol = [x["folder"] for x in r["runs"]]
    check("runs: suffix variants kept, other names/future dropped",
          fol == ["2026-11-10-XMPL", "2026-07-20-XMPL-Grok", "2026-07-20-XMPL-1430", "2026-07-20-XMPL"], str(fol))
    by = {x["folder"]: x for x in r["runs"]}
    check("run fields", by["2026-07-20-XMPL"]["has_thesis"] and by["2026-07-20-XMPL"]["mode"] == "legacy"
          and by["2026-07-20-XMPL-Grok"]["mode"] == "simulated" and not by["2026-11-10-XMPL"]["has_thesis"]
          and by["2026-07-20-XMPL"]["verdict_line"] and "HOLD" in by["2026-07-20-XMPL"]["verdict_line"],
          str(by["2026-07-20-XMPL"]))
    r2 = run(t, outdir=os.path.join(t[3], "2026-11-10-XMPL"))
    check("runs exclude outdir", "2026-11-10-XMPL" not in [x["folder"] for x in r2["runs"]])
    check("runs-only summary", "No prior decisions" in r2["summary"] and "3 prior runs" in r2["summary"],
          r2["summary"])
    shutil.rmtree(t[0])


def test_empty_and_malformed():
    t = tree([])
    r = run(t)
    check("empty history", r["decisions"] == [] and r["runs"] == [] and r["chain"] == []
          and r["summary"] == "No prior decisions or runs on XMPL.", r["summary"])
    shutil.rmtree(t[0])
    bad = "### DEC-20261102-100000 — 2026-11-02 — broken (thesis)\n- Ticker(s): XMPL.DE\n- Ref-price: ???\n" \
          "- Horizon-days: banana\n- Trigger: nonsense\n- Outcome: open\n"
    t = tree([("DEC-20261102-100000", bad),
              ("DEC-20261103-100000", "not an entry at all \x00 ###\n"),
              ("DEC-20261104-100000", entry("DEC-20261104-100000", "2026-11-04"))],
             legacy="### DEC-954 — 2026-07-30 — Legacy sold (trade)\n- Ticker(s): XMPL.DE\n- Stance: SELL\n")
    r = run(t)
    ids = [d["id"] for d in r["decisions"]]
    check("malformed entry tolerated, others kept", ids == ["DEC-20261104-100000", "DEC-20261102-100000",
                                                           "DEC-954"], str(ids))
    leg = r["decisions"][-1]
    check("legacy entry has partial fields", leg["stance"] == "SELL" and leg["ref_price"] is None
          and leg["review_by"] is None and not leg["overdue"])
    check("bad ref price -> None, not crash", r["decisions"][1]["ref_price"] is None)
    shutil.rmtree(t[0])
    t = tree([])
    os.remove(t[2])
    r = run(t)  # missing legacy log is simply absent history
    check("missing log tolerated", r["decisions"] == [] and isinstance(r["gaps"], list))
    shutil.rmtree(t[0])


class Fetch:
    def __init__(self, close=140.0, raises=False):
        self.calls, self.close, self.raises = [], close, raises

    def __call__(self, sym, period="2y", interval="1d"):
        self.calls.append((sym, period))
        if self.raises or sym.endswith("=X"):
            raise RuntimeError("boom")
        idx = pd.bdate_range("2026-10-01", "2026-11-12")
        return pd.DataFrame({"Close": [self.close] * len(idx)}, index=idx)


def test_prices():
    ents = [("DEC-20261101-100000", entry("DEC-20261101-100000", "2026-11-01", ref="130 EUR")),
            ("DEC-20261001-100000", entry("DEC-20261001-100000", "2026-10-01", ref="$150 USD"))]
    t = tree(ents)
    real = pc.yf_history, pc.traded_history
    try:
        f = Fetch()
        pc.yf_history = pc.traded_history = f
        r = run(t, prices=False)
        check("--no-prices makes no fetch", f.calls == [])
        check("--no-prices gap noted", all("gap" in d for d in r["decisions"]) and
              all(d["move_since_pct"] is None for d in r["decisions"]))
        r = run(t, prices=True)
        by = {d["id"]: d for d in r["decisions"]}
        check("one fetch of each series, adjusted and traded, reused across entries, XMPL.DE symbol",
              [sym for sym, _ in f.calls if sym == "XMPL.DE"] == ["XMPL.DE"] * 2, str(f.calls))
        check("move_since_pct computed", by["DEC-20261101-100000"]["move_since_pct"] == 7.69,
              str(by["DEC-20261101-100000"]))
        check("unconvertible currency mismatch -> gap, no move", by["DEC-20261001-100000"]["move_since_pct"] is None
              and "currency mismatch" in by["DEC-20261001-100000"]["gap"]
              and any("currency mismatch" in g for g in r["gaps"]))
        pc.yf_history = pc.traded_history = Fetch(raises=True)
        r = run(t, prices=True)
        check("fetch failure -> gap, still returns", len(r["decisions"]) == 2
              and all(d["move_since_pct"] is None and "gap" in d for d in r["decisions"])
              and any("price fetch failed" in g for g in r["gaps"]))
    finally:
        pc.yf_history, pc.traded_history = real
    shutil.rmtree(t[0])


def test_ref_prices_for_named_companies():
    """Legacy quotes that name the company match through verified aliases; uncertain names stay blank."""
    # Real companies, so that config/entities.json does the matching; the baskets and prices are invented.
    ids = "DEC-20261012-090000"
    t = tree([(ids, entry(ids, "2026-10-12", ticker="9999.HK, 2015.HK, AAA, BBB, 9961.HK",
                          ref="NetEase HK$155.3; Li Auto HK$98.35; AAA $71.20; BBB $18.45; "
                              "Trip.com HK$402.6 (2026-10-12)"))])
    try:
        got = {tk: run(t, tk)["decisions"][0] for tk in ("9999.HK", "2015.HK", "9961.HK", "AAA")}
        check("named NetEase/Li Auto/Trip.com quotes reach their own Hong Kong listings",
              [(got[tk]["ref_price"], got[tk]["ref_ccy"]) for tk in ("9999.HK", "2015.HK", "9961.HK")]
              == [(155.3, "HKD"), (98.35, "HKD"), (402.6, "HKD")], str(got))
        check("the named quote does not displace ticker-labelled quotes",
              (got["AAA"]["ref_price"], got["AAA"]["ref_ccy"]) == (71.2, "USD"), str(got["AAA"]))
        # AAA.TW and BBB.T share the quotes' currencies, so only the verified name can pick TSMC and Toyota.
        t2 = tree([("DEC-20261012-100000", entry(
            "DEC-20261012-100000", "2026-10-12", ticker="AAA.TW, 2330.TW, 7203.T, BBB.T",
            ref="Toyota ¥2,840; TSMC TWD 1,045; spot 2026-10-12"))])
        try:
            toyota = run(t2, "7203.T")["decisions"][0]
            tsmc = run(t2, "2330.TW")["decisions"][0]
            other = run(t2, "BBB.T")["decisions"][0]
            check("Toyota and TSMC quotes follow verified name aliases",
                  (toyota["ref_price"], toyota["ref_ccy"], tsmc["ref_price"], tsmc["ref_ccy"])
                  == (2840.0, "JPY", 1045.0, "TWD"), str((toyota, tsmc)))
            check("a listing the prose does not name stays blank",
                  (other["ref_price"], other["ref_ccy"]) == (None, None), str(other))
            t3 = tree([("DEC-20261012-110000", entry(
                "DEC-20261012-110000", "2026-10-12", ticker="9999.HK, 9961.HK",
                ref="Unknownco HK$155.3; Trip.com HK$402.6"))])
            try:
                unknown = run(t3, "9999.HK")["decisions"][0]
                known = run(t3, "9961.HK")["decisions"][0]
                check("an unverified name stays blank while its neighbour resolves",
                      (unknown["ref_price"], known["ref_price"]) == (None, 402.6), str((unknown, known)))
            finally:
                shutil.rmtree(t3[0])
            t4 = tree([("DEC-20261012-120000", entry(
                "DEC-20261012-120000", "2026-10-12", ticker="9999.HK, NTES", ref="NetEase HK$155.3; spot"))])
            try:
                hk = run(t4, "9999.HK")["decisions"][0]
                us = run(t4, "NTES")["decisions"][0]
                check("a shared issuer name resolves only when the quote units pick one listing",
                      (hk["ref_price"], hk["ref_ccy"], us["ref_price"], us["ref_ccy"])
                      == (155.3, "HKD", None, None), str((hk, us)))
            finally:
                shutil.rmtree(t4[0])
        finally:
            shutil.rmtree(t2[0])
    finally:
        shutil.rmtree(t[0])


def test_moves_convert_pounds_and_other_currencies():
    """Pounds, pence and other currencies convert to the listing close before the move; uncorroborated quotes stay blank."""
    day = pd.to_datetime(["2026-08-24", "2026-12-31"])
    t = tree([("DEC-20260824-090000", entry("DEC-20260824-090000", "2026-08-24", ticker="SGLN", ref="£66.43"))])
    t2 = tree([("DEC-20260824-090001", entry("DEC-20260824-090001", "2026-08-24", ticker="AAA", ref="€100"))])
    try:
        with served_by_yahoo({"SGLN.L": pd.Series([6643.0, 7307.3], index=day)}, units={"SGLN.L": "GBp"}):
            pence = run(t, "SGLN", asof="2026-12-31", prices=True)["decisions"][0]
        check("pounds convert to pence before the move",
              (pence["ref_price"], pence["ref_ccy"], pence["move_since_pct"]) == (66.43, "GBP", 10.0), str(pence))
        with served_by_yahoo({"AAA": pd.Series([110.0, 121.0], index=day),
                              "EURUSD=X": pd.Series([1.10, 1.10], index=day)}):
            cross = run(t2, "AAA", asof="2026-12-31", prices=True)["decisions"][0]
        check("another currency converts at the entry-date FX rate before the move",
              (cross["ref_price"], cross["ref_ccy"], cross["move_since_pct"]) == (100.0, "EUR", 10.0), str(cross))
        with served_by_yahoo({"AAA": pd.Series([110.0, 121.0], index=day)}):
            missing = run(t2, "AAA", asof="2026-12-31", prices=True)["decisions"][0]
        check("a currency mismatch with no FX rate stays blank",
              missing["move_since_pct"] is None and "currency mismatch" in missing["gap"], str(missing))
        with served_by_yahoo({"AAA": pd.Series([300.0, 330.0], index=day),
                              "EURUSD=X": pd.Series([1.10, 1.10], index=day)}):
            odd = run(t2, "AAA", asof="2026-12-31", prices=True)["decisions"][0]
        check("a converted quote far from the entry close stays blank",
              odd["ref_price"] is None and odd["ref_ccy"] is None and odd["move_since_pct"] is None
              and "match uncertain" in odd["gap"], str(odd))
    finally:
        shutil.rmtree(t[0])
        shutil.rmtree(t2[0])


def recorded_run():
    """(id, ticker, run folder) of the oldest recorded entry whose Link names a run of its one ticker on its own
    day, read straight from the files; None where the records are not checked out."""
    for path in sorted(glob.glob(os.path.join(ROOT, "decisions", "DEC-*.md"))):
        with open(path, encoding="utf-8") as f:
            text = f.read()
        tk = re.search(r"(?m)^- Ticker\(s\): (\S+)$", text)
        dec_id = os.path.basename(path)[:-3]
        folder = tk and f"{dec_id[4:8]}-{dec_id[8:10]}-{dec_id[10:12]}-{tk.group(1)}"
        if folder and f"theses/{folder}/" in text and os.path.isdir(os.path.join(ROOT, "theses", folder)):
            return dec_id, tk.group(1), folder
    return None


def test_cli_and_real():
    t = tree([("DEC-20261101-100000", entry("DEC-20261101-100000", "2026-11-01"))])
    out = os.path.join(t[0], "out")
    p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "prior_context.py"), "XMPL", out,
                        "--no-prices", "--asof", "2026-11-12", "--dir", t[1], "--log", t[2],
                        "--theses", t[3]], capture_output=True, text=True, encoding="utf-8")
    ok = p.returncode == 0 and os.path.isfile(os.path.join(out, "prior_context.json"))
    data = json.loads(p.stdout) if ok else {}
    check("cli writes prior_context.json + jprint", ok and data["decisions"][0]["id"] == "DEC-20261101-100000",
          p.stderr[-200:])
    shutil.rmtree(t[0])
    real = recorded_run()
    if real is None:
        print("skip  real data: a recorded entry and its run  (decisions/ and theses/ not present in this checkout)")
    else:
        dec_id, ticker, folder = real
        r = pc.prior_context(ticker, prices=False, asof=folder[:10])
        check("real data: a recorded entry and its run folder are found by its ticker",
              dec_id in [d["id"] for d in r["decisions"]] and folder in [x["folder"] for x in r["runs"]],
              f"{len(r['decisions'])} decs, {len(r['runs'])} runs")
    r = pc.prior_context("BOOK", prices=False)
    check("real data: BOOK never matches", r["decisions"] == [] and r["runs"] == [])


def test_entities():
    """Cross-listings through config/entities.json; the root rule only within one exchange."""
    yes = [("BIDU", "9888.HK"), ("9888HK", "BIDU"), ("9888", "BIDU"), ("NNND", "0700.HK"), ("700.HK", "TCEHY"),
           ("HY9H.F", "000660.KS"), ("BABA", "9988.HK"), ("RIO", "RIO.L"), ("RIO.AX", "RIO.L"), ("ASML", "ASML.AS")]
    no = [("2015.T", "2015.HK"), ("2015.T", "LI"), ("BIDU", "BABA"), ("9988.HK", "9888.HK"), ("BOOK", "BIDU"),
          ("BHP.L", "RIO.L"), ("", "BIDU")]
    for a, b in yes:
        check(f"same_entity({a!r},{b!r})", ent.same_entity(a, b) and pc.same_name(b, a))
    for a, b in no:
        check(f"not same_entity({a!r},{b!r})", not ent.same_entity(a, b))
    check("resolve: bare root of a registered listing; unknown -> None",
          ent.resolve("9888") == "baidu" and ent.resolve("2015.T") is None and ent.resolve("NVDA") is None)
    check("ads_ratio only on the American listing", ent.ads_ratio("BIDU") == 8 and ent.ads_ratio("9888.HK") is None
          and ent.ads_ratio("RIO") == 1 and ent.ads_ratio("RIO.L") is None)
    check("listings of an unregistered name is itself", ent.listings("nvda") == ["NVDA"])
    p = ent.peers("0700.HK")
    check("peers: one ticker per issuer (BABA / 9988.HK counted once)",
          sum(ent.same_entity(x, "BABA") for x in p) == 1 and not any(ent.same_entity(x, "0700.HK") for x in p), str(p))
    check("themes from taxonomy members (IBKR symbol 1024 -> 1024.HK)", "china_internet" in ent.themes("1024.HK"))
    rel = ent.related("1024.HK")
    check("related: same cluster with reason", rel.get("BABA") == "theme:china_internet", str(rel))
    reg = json.load(open(os.path.join(ROOT, "config", "entities.json"), encoding="utf-8"))
    seen = {}
    for eid, e in reg["entities"].items():
        for t in e.get("listings", []) + e.get("aliases", []):
            check(f"registry: {t} listed once", t not in seen, f"{t} in {seen.get(t)} and {eid}")
            seen[t] = eid
        for k in (e.get("ads_ratio") or {}):
            check(f"registry: ads_ratio key {k} is a listing of {eid}", k in e.get("listings", []))
    # prior_context: a 9888.HK run sees the BIDU decision and runs; a 0700.HK run sees an open BABA call
    t = tree([("DEC-20261101-100000", entry("DEC-20261101-100000", "2026-11-01", ticker="BIDU", ref="80 USD")),
              ("DEC-20261102-100000", entry("DEC-20261102-100000", "2026-11-02", ticker="BABA", ref="120 USD")),
              ("DEC-20261103-100000", entry("DEC-20261103-100000", "2026-11-03", ticker="9988.HK", ref="110 HKD",
                                             outcome="killed: stop"))],
             runs=["2026-11-01-BIDU", "2026-11-05-9888.HK", "2026-11-06-2015.T"])
    try:
        r = run(t, ticker="9888.HK")
        check("9888.HK finds the BIDU decision and both runs",
              [d["id"] for d in r["decisions"]] == ["DEC-20261101-100000"]
              and sorted(x["folder"] for x in r["runs"]) == ["2026-11-01-BIDU", "2026-11-05-9888.HK"], str(r["runs"]))
        check("entity block", r["entity"]["entity"] == "baidu" and r["entity"]["listings"] == ["BIDU", "9888.HK"])
        r = run(t, ticker="0700.HK")
        check("0700.HK: open BABA decision is related (peer), the killed 9988.HK one is not",
              [x["id"] for x in r["related"]] == ["DEC-20261102-100000"] and "peer" in r["related"][0]["why"]
              and r["decisions"] == [], str(r["related"]))
        r = run(t, ticker="2015.HK")
        check("2015.HK does not pick up a 2015.T run", r["runs"] == [], str(r["runs"]))
    finally:
        shutil.rmtree(t[0], ignore_errors=True)


if __name__ == "__main__":
    test_names()
    test_ordering_and_truncation()
    test_ref_price_reads_past_date_and_bare_code()
    test_ref_prices_for_hong_kong_basket()
    test_ref_prices_for_separate_listings()
    test_single_ticker_ref_prices_after_fx_context()
    test_overdue_triggers_chain()
    test_runs()
    test_empty_and_malformed()
    test_prices()
    test_ref_prices_for_named_companies()
    test_moves_convert_pounds_and_other_currencies()
    test_cli_and_real()
    test_entities()
    print(f"\n{len(FAILURES)} failure(s): {FAILURES}" if FAILURES else "\nall prior_context tests passed")
    sys.exit(1 if FAILURES else 0)
