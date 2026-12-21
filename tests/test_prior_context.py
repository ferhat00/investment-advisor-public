"""Offline tests for tools/prior_context.py (prior decisions/runs feed).

No network: decisions/theses are temp trees and prior_context.yf_history is monkeypatched.
Run: python tests/test_prior_context.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

import pandas as pd

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import prior_context as pc  # noqa: E402
import entities as ent  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def entry(dec_id, date, ticker="ENR.DE", ref="130.14 EUR", stance="WAIT-FOR 0% now", review_by="2027-02-12",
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


def run(tmp_parts, ticker="ENR", **kw):
    _, ddir, log, theses = tmp_parts
    kw.setdefault("asof", "2026-11-12")
    kw.setdefault("prices", False)
    return pc.prior_context(ticker, ddir=ddir, log=log, theses=theses, **kw)


def test_names():
    yes = [("ENR", "ENR.DE"), ("enr", "ENR.DE"), ("3750HK", "3750.HK"), ("3750", "3750.HK"),
           ("0700.HK", "700.HK"), ("BRK-B", "brk-b"), ("ENR.DE", "ENR")]
    no = [("BOOK", "BOOK"), ("NVDA", "NVDL"), ("BRK-B", "BRK-A"), ("ENR", "ENRG"), ("", "ENR"),
          ("BOOK", "BOOK.L")]
    for a, b in yes:
        check(f"same_name({a!r},{b!r})", pc.same_name(a, b))
    for a, b in no:
        check(f"not same_name({a!r},{b!r})", not pc.same_name(a, b))
    check("ticker_root table", pc.ticker_root("ENR.DE") == "ENR" and pc.ticker_root("3750HK") == "3750"
          and pc.ticker_root("BRK-B") == "BRK-B" and pc.ticker_root(None) == "")
    for f, t, ok in [("2026-11-11-ENR", "ENR", True), ("2026-07-22-ENR-Grok", "ENR", True),
                     ("2026-07-22-ENR-1430", "ENR", True), ("2026-07-22-ENR-FULL", "ENR", True),
                     ("2026-07-22-ENR.DE", "ENR", True), ("2026-07-22-ENR-SCAN", "ENR", True),
                     ("2026-07-22-NVDL", "NVDA", False), ("2026-07-22-BRK-B", "BRK", False),
                     ("2026-07-22-PORTFOLIO", "BOOK", False)]:
        check(f"run_matches {f} vs {t}", pc.run_matches(f, t) == ok)


def test_ordering_and_truncation():
    ents = [("DEC-20261001-100000", entry("DEC-20261001-100000", "2026-10-01")),
            ("DEC-20261101-100000", entry("DEC-20261101-100000", "2026-11-01", ticker="ENR")),
            ("DEC-20260901-100000", entry("DEC-20260901-100000", "2026-09-01", ticker="NVDA")),
            ("DEC-20260801-100000", entry("DEC-20260801-100000", "2026-08-01", ticker="BOOK, ENR.DE")),
            ("DEC-20260701-100000", entry("DEC-20260701-100000", "2026-07-01", ticker="BOOK"))]
    t = tree(ents)
    r = run(t)
    ids = [d["id"] for d in r["decisions"]]
    check("newest first, only ENR (BOOK-only/NVDA excluded)",
          ids == ["DEC-20261101-100000", "DEC-20261001-100000", "DEC-20260801-100000"], str(ids))
    r2 = run(t, max_n=2)
    check("--max truncates + reports", len(r2["decisions"]) == 2 and r2["truncated"] == 1)
    check("fields", r["decisions"][0]["stance"] == "WAIT-FOR" and r["decisions"][0]["ref_price"] == 130.14
          and r["decisions"][0]["ref_ccy"] == "EUR" and r["decisions"][0]["type"] == "thesis")
    check("summary", r["summary"].startswith("3 prior decisions (latest DEC-20261101-100000 WAIT-FOR at 130.14 EUR"),
          r["summary"])
    r3 = run(t, asof="2026-09-15")
    check("--asof excludes later entries", [d["id"] for d in r3["decisions"]] ==
          ["DEC-20260801-100000"])
    shutil.rmtree(t[0])


def test_overdue_triggers_chain():
    trig = ["- Trigger: ENR.DE close <= 122 EUR -> BUY", "- Trigger: event: Q1 print >= 5 GW",
            "- Kill: ENR.DE weekly-close < 95 EUR"]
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
          and by["DEC-20261001-100000"]["triggers"][1] == "event: Q1 print >= 5 GW"
          and by["DEC-20261001-100000"]["kills"] == ["ENR.DE weekly-close < 95 EUR"])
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
    runs = ["2026-11-11-ENR", "2026-07-22-ENR", "2026-07-22-ENR-Grok", "2026-07-22-ENR-1430",
            "2026-07-22-NVDL", "2026-06-01-PORTFOLIO", "2026-12-30-ENR"]
    t = tree([], runs=runs)
    thesis = os.path.join(t[3], "2026-07-22-ENR")
    with open(os.path.join(thesis, "THESIS.md"), "w", encoding="utf-8") as f:
        f.write("## CIO hard call\n> **HOLD 30 sh; add 138-145.** Conviction 5/10\n")
    with open(os.path.join(t[3], "2026-07-22-ENR-Grok", "run_manifest.json"), "w") as f:
        json.dump({"schema": 1, "mode": "simulated"}, f)
    r = run(t)
    fol = [x["folder"] for x in r["runs"]]
    check("runs: suffix variants kept, other names/future dropped",
          fol == ["2026-11-11-ENR", "2026-07-22-ENR-Grok", "2026-07-22-ENR-1430", "2026-07-22-ENR"], str(fol))
    by = {x["folder"]: x for x in r["runs"]}
    check("run fields", by["2026-07-22-ENR"]["has_thesis"] and by["2026-07-22-ENR"]["mode"] == "legacy"
          and by["2026-07-22-ENR-Grok"]["mode"] == "simulated" and not by["2026-11-11-ENR"]["has_thesis"]
          and by["2026-07-22-ENR"]["verdict_line"] and "HOLD" in by["2026-07-22-ENR"]["verdict_line"],
          str(by["2026-07-22-ENR"]))
    r2 = run(t, outdir=os.path.join(t[3], "2026-11-11-ENR"))
    check("runs exclude outdir", "2026-11-11-ENR" not in [x["folder"] for x in r2["runs"]])
    check("runs-only summary", "No prior decisions" in r2["summary"] and "3 prior runs" in r2["summary"],
          r2["summary"])
    shutil.rmtree(t[0])


def test_empty_and_malformed():
    t = tree([])
    r = run(t)
    check("empty history", r["decisions"] == [] and r["runs"] == [] and r["chain"] == []
          and r["summary"] == "No prior decisions or runs on ENR.", r["summary"])
    shutil.rmtree(t[0])
    bad = "### DEC-20261102-100000 — 2026-11-02 — broken (thesis)\n- Ticker(s): ENR.DE\n- Ref-price: ???\n" \
          "- Horizon-days: banana\n- Trigger: nonsense\n- Outcome: open\n"
    t = tree([("DEC-20261102-100000", bad),
              ("DEC-20261103-100000", "not an entry at all \x00 ###\n"),
              ("DEC-20261104-100000", entry("DEC-20261104-100000", "2026-11-04"))],
             legacy="### DEC-054 — 2026-07-30 — Legacy sold (trade)\n- Ticker(s): ENR.DE\n- Stance: SELL\n")
    r = run(t)
    ids = [d["id"] for d in r["decisions"]]
    check("malformed entry tolerated, others kept", ids == ["DEC-20261104-100000", "DEC-20261102-100000",
                                                           "DEC-054"], str(ids))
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
        if self.raises:
            raise RuntimeError("boom")
        idx = pd.bdate_range("2026-10-01", "2026-11-12")
        return pd.DataFrame({"Close": [self.close] * len(idx)}, index=idx)


def test_prices():
    ents = [("DEC-20261101-100000", entry("DEC-20261101-100000", "2026-11-01", ref="130 EUR")),
            ("DEC-20261001-100000", entry("DEC-20261001-100000", "2026-10-01", ref="$150 USD"))]
    t = tree(ents)
    real = pc.yf_history
    try:
        f = Fetch()
        pc.yf_history = f
        r = run(t, prices=False)
        check("--no-prices makes no fetch", f.calls == [])
        check("--no-prices gap noted", all("gap" in d for d in r["decisions"]) and
              all(d["move_since_pct"] is None for d in r["decisions"]))
        r = run(t, prices=True)
        by = {d["id"]: d for d in r["decisions"]}
        check("one fetch reused across entries, ENR.DE symbol", f.calls and len(f.calls) == 1
              and f.calls[0][0] == "ENR.DE", str(f.calls))
        check("move_since_pct computed", by["DEC-20261101-100000"]["move_since_pct"] == 7.69,
              str(by["DEC-20261101-100000"]))
        check("currency mismatch -> gap, no move", by["DEC-20261001-100000"]["move_since_pct"] is None
              and "currency mismatch" in by["DEC-20261001-100000"]["gap"]
              and any("currency mismatch" in g for g in r["gaps"]))
        pc.yf_history = Fetch(raises=True)
        r = run(t, prices=True)
        check("fetch failure -> gap, still returns", len(r["decisions"]) == 2
              and all(d["move_since_pct"] is None and "gap" in d for d in r["decisions"])
              and any("price fetch failed" in g for g in r["gaps"]))
    finally:
        pc.yf_history = real
    shutil.rmtree(t[0])


def test_cli_and_real():
    t = tree([("DEC-20261101-100000", entry("DEC-20261101-100000", "2026-11-01"))])
    out = os.path.join(t[0], "out")
    p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "prior_context.py"), "ENR", out,
                        "--no-prices", "--asof", "2026-11-12", "--dir", t[1], "--log", t[2],
                        "--theses", t[3]], capture_output=True, text=True, encoding="utf-8")
    ok = p.returncode == 0 and os.path.isfile(os.path.join(out, "prior_context.json"))
    data = json.loads(p.stdout) if ok else {}
    check("cli writes prior_context.json + jprint", ok and data["decisions"][0]["id"] == "DEC-20261101-100000",
          p.stderr[-200:])
    shutil.rmtree(t[0])
    r = pc.prior_context("ENR", prices=False, asof="2026-11-12")
    check("real data: ENR has DEC-20261111-105908 and run 2026-07-22-ENR",
          "DEC-20261111-105908" in [d["id"] for d in r["decisions"]]
          and "2026-07-22-ENR" in [x["folder"] for x in r["runs"]],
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
    test_overdue_triggers_chain()
    test_runs()
    test_empty_and_malformed()
    test_prices()
    test_cli_and_real()
    test_entities()
    print(f"\n{len(FAILURES)} failure(s): {FAILURES}" if FAILURES else "\nall prior_context tests passed")
    sys.exit(1 if FAILURES else 0)
