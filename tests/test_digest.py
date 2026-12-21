#!/usr/bin/env python3
"""Digest builder (tools/digest.py): ids, anchors, quarantine, check. Offline; temp folders only."""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import digest  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"  -- {detail}"))
    if not ok:
        FAILURES.append(name)


PACK = {
    "as_of": "2026-12-11",
    "quote": {"ticker": "TEST", "name": "Test plc", "price": 30.405, "currency": "USD", "market_cap": 12.8e9,
              "shares_out": 421.8e6, "pe_ttm": 8.05, "dividend_yield_pct": 0.0,
              "analyst_target_mean": 55.0, "analyst_rec": "buy", "n_analysts": 12},
    "financial_trends": {"fiscal_years": ["2025-12-31", "2024-12-31"], "revenue": [3.619e9, 2.819e9],
                         "net_income": [978e6, 112e6]},
    "fundamentals": {"stale": True, "banner": "STALE FUNDAMENTALS: test banner"},
    "price_stats": {"ret_1m_pct": -27.27},
}


def make(extra=None, quarantine=None):
    tmp = tempfile.mkdtemp()
    rd = os.path.join(tmp, "2026-12-11-TEST")
    os.makedirs(rd)
    files = {"data_pack.json": PACK, "technicals.json": {"asof_date": "2026-12-11", "ema20": 36.02, "rsi14": 27.93},
             "valuation_comps.json": {"TEST": {"pe_fwd": 8.47, "ev_ebitda": 4.38, "ps": 2.88},
                                      "PEER": {"pe_fwd": 13.35, "ev_ebitda": 3.97, "ps": 3.11}},
             "pack_manifest.json": {"finished": "2026-12-11T10:00:00Z", "attention": ["dividend"],
                                    "jobs": [{"job": "dividend", "status": "degraded", "output": "dividend.json",
                                              "error": None, "warnings": ["STALE FUNDAMENTALS: x"]}]}}
    files.update(extra or {})
    if quarantine is not None:
        files["quarantine.json"] = {"items": quarantine}
    for name, obj in files.items():
        with open(os.path.join(rd, name), "w") as fh:
            json.dump(obj, fh)
    return tmp, rd


def test_ids_and_format():
    check("fact id is stable and file:path keyed",
          digest.fact_id("data_pack.json", "quote.price") == digest.fact_id("data_pack.json", "quote.price")
          and digest.fact_id("data_pack.json", "quote.price") != digest.fact_id("risk.json", "quote.price"))
    check("4 significant figures", digest.render_value(30.405, "num") in ("30.4", "30.41") and
          digest.render_value(0.0007, "num") == "0.0007" and digest.render_value(1.16, "num") == "1.16")
    check("big numbers", digest.render_value(12.8e9, "big") == "12.8bn" and digest.render_value(549e6, "big") == "549M")
    check("pct and multiple suffixes", digest.render_value(-27.27, "pct") == "-27.27%" and
          digest.render_value(8.05, "x") == "8.05x")
    check("dict values are not shown as text", digest.render_value({"a": 1}, "text") is None)
    check("dates from epoch seconds, as a number or a string", digest.render_value(1801688400, "date") == "2027-02-03"
          and digest.render_value("1801688400", "date") == "2027-02-03"
          and digest.render_value("2027-02-03T21:00:00", "date") == "2027-02-03")
    check("denylist matches nested and leaf names", digest.denied("quote.analyst_target_mean", ["analyst_target*"])
          and not digest.denied("quote.price", ["analyst_target*"]))


def test_build():
    tmp, rd = make(quarantine=[{"field": "data_pack.json:quote.shares_out", "severity": "error",
                                "check": "ads_share_count: test", "suggested_fix": "divide"},
                               {"field": "data_pack.json:quote.dividend_yield_pct", "severity": "warn",
                                "check": "dividend_zero: test", "suggested_fix": "use declared"}])
    try:
        res = digest.build(rd, "Evaluate TEST over 24 months against VWRP.L. Held: no.")
        text = open(os.path.join(rd, "SHARED_DIGEST.md")).read()
        facts = json.load(open(os.path.join(rd, "digest_facts.json")))["facts"]
        check("digest and facts written", res["written"] == ["SHARED_DIGEST.md", "digest_facts.json"])
        check("question line present", "**Question:** Evaluate TEST over 24 months" in text)
        check("no street anchor field in the digest or the facts",
              "55" not in text.split("## Data gaps")[0].split("Data warnings")[1].split("## 2.")[0]
              and not any("analyst" in f["path"] for f in facts.values()))
        check("data warnings first: banner and quarantine items", text.index("Data warnings") < text.index("## 1.")
              and "STALE FUNDAMENTALS: test banner" in text and "ads_share_count" in text)
        sid = digest.fact_id("data_pack.json", "quote.shares_out")
        check("quarantined error field shown without its value",
              f"shares out QUARANTINED (ads_share_count) [{sid}]" in text and "421.8M" not in text)
        did = digest.fact_id("data_pack.json", "quote.dividend_yield_pct")
        check("warned field flagged", f"0% (flag: dividend_zero) [{did}]" in text)
        check("series table with ids", "| Revenue [" in text and "3.619bn | 2.819bn" in text)
        check("peer table marks the subject", "| TEST (subject) [" in text and "| PEER [" in text)
        check("CIO slots marked", "(CIO)" in text and "<!-- CIO:" in text)
        check("degraded job reason summarised", "statement-driven; fundamentals stale" in text)
        check("absent pack files listed as gaps", "`risk.json` not in the pack" in text)
        check("every id in the text resolves", all(i in facts for i in digest.FACT_RE.findall(text)))
        check("refuses to overwrite without --force", _raises(lambda: digest.build(rd)))
        c = digest.check(rd)
        check("check passes on the built digest", c["ok"], str(c["errors"]))
        # a hand edit to a fact line is caught
        pid = digest.fact_id("data_pack.json", "quote.price")
        edited = text.replace(f"Price 30.41 USD [{pid}]", f"Price 31.00 USD [{pid}]").replace(
            f"Price 30.4 USD [{pid}]", f"Price 31.00 USD [{pid}]")
        with open(os.path.join(rd, "SHARED_DIGEST.md"), "w") as fh:
            fh.write(edited + "- Bogus figure 12 [F-00000000]\n- consensus target $60 per share\n")
        c = digest.check(rd)
        errs = " ".join(c["errors"])
        check("check catches an edited fact line", pid in errs, errs)
        check("check catches an unknown id", "F-00000000" in errs, errs)
        check("check catches an anchor added by hand", "street anchor" in errs, errs)
        # CIO text without ids is counted, not checked
        with open(os.path.join(rd, "SHARED_DIGEST.md"), "w") as fh:
            fh.write(text + "- Q3 revenue 1,006M (sources/filing_facts.json)\n")
        c = digest.check(rd)
        check("hand lines without ids pass and are counted", c["ok"] and c["hand_lines"] >= 1, str(c))
    finally:
        shutil.rmtree(tmp)


def test_prior_context_stays_out_of_digest():
    tmp, rd = make(extra={"pack_manifest.json": {
        "finished": "2026-12-11T10:00:00Z",
        "attention": ["prior_context", "dividend"],
        "jobs": [
            {"job": "prior_context", "status": "degraded", "output": "prior_context.json",
             "error": None, "warnings": ["gaps: DEC-20261030-142718: currency mismatch: ref GBP vs INTC quote"]},
            {"job": "dividend", "status": "degraded", "output": "dividend.json",
             "error": None, "warnings": ["STALE FUNDAMENTALS: x"]},
        ],
    }})
    try:
        res = digest.build(rd, "Evaluate TEST over 24 months against VWRP.L. Held: no.")
        text = open(os.path.join(rd, "SHARED_DIGEST.md")).read()
        check("prior_context job does not block digest build", res["written"] == ["SHARED_DIGEST.md", "digest_facts.json"])
        check("DEC id from prior_context never appears", "DEC-" not in text)
        check("prior_context is not listed as a pack job to look at", "prior_context" not in text)
        check("other degraded jobs still surface", "dividend" in text)
    finally:
        shutil.rmtree(tmp)


def test_anchor_guard():
    tmp, rd = make()
    try:
        spec = json.load(open(digest.SPEC))
        spec["denylist"] = []
        spec["sections"][0]["fields"].append({"label": "street price target", "path": "quote.analyst_target_mean",
                                              "fmt": "num"})
        check("a spec that would show an anchor is refused at build time",
              _raises(lambda: digest.Builder(rd, spec).build("q")))
    finally:
        shutil.rmtree(tmp)


def test_provenance_and_lint():
    import provenance_check
    import verdicts
    tmp, rd = make()
    try:
        digest.build(rd, "Evaluate TEST over 24 months against VWRP.L. Held: no.")
        pid = digest.fact_id("data_pack.json", "quote.price")
        r = provenance_check.fact_id_check(f"Price 30.41 [{pid}] and F-deadbeef", rd)
        check("provenance: cited ids resolve, an unknown one is listed", r == {"cited": 2, "unknown": ["F-deadbeef"]}, str(r))
        check("provenance: a memo citing no ids is not checked", provenance_check.fact_id_check("no ids", rd) is None)
        os.makedirs(os.path.join(rd, "reports"))
        man = {"schema": 2, "run_id": "2026-12-11-TEST", "request_type": "single-equity", "mode": "committee",
               "roster": {"voting": ["a", "b"], "overlays": [], "redteam": [], "core": ["a", "b"]}}
        json.dump(man, open(os.path.join(rd, "run_manifest.json"), "w"))
        for stem, ev in (("a", [f"price 30.41 [{pid}]"]), ("b", ["price 30.41 (data_pack.json)"])):
            v = {"seat": stem, "round": 1, "stance": "NEUTRAL", "conviction": 3, "p_thesis": None, "fair_value": None,
                 "evidence": ev}
            with open(os.path.join(rd, "reports", stem + ".md"), "w") as fh:
                fh.write("text\n\n## VERDICT\n```json\n" + json.dumps(v) + "\n```\n")
        w = verdicts.lint_run(rd, strict=False)["warnings"]
        check("lint: a seat whose evidence cites no fact id is warned, one that cites one is not",
              any(x.startswith("b: evidence cites no digest fact id") for x in w)
              and not any(x.startswith("a: evidence") for x in w), str(w))
    finally:
        shutil.rmtree(tmp)


def test_flagged_peer_rows():
    q = [{"field": "valuation_comps.json:PEER", "value": None, "check": "known_defect comps-mix (peer PEER): x",
          "severity": "warn", "suggested_fix": "y", "source": "z"},
         {"field": "valuation_comps.json:TEST", "value": None, "check": "known_defect bad-row: x",
          "severity": "error", "suggested_fix": "y", "source": "z"}]
    tmp, rd = make(quarantine=q)
    try:
        digest.build(rd, "Evaluate TEST over 24 months against VWRP.L. Held: no.")
        text = open(os.path.join(rd, "SHARED_DIGEST.md")).read()
        rows = [ln for ln in text.splitlines() if ln.startswith("| PEER") or ln.startswith("| TEST")]
        check("peers: a warn-flagged row carries its flag, an error row is QUARANTINED",
              any("(flag: known_defect comps-mix (peer PEER))" in r for r in rows)
              and any("QUARANTINED (known_defect bad-row)" in r and "4.38" not in r for r in rows), str(rows))
        check("peers: flagged rows pass digest check", digest.check(rd)["ok"], str(digest.check(rd)))
    finally:
        shutil.rmtree(tmp)


def _raises(fn):
    try:
        fn()
    except Exception:
        return True
    return False


if __name__ == "__main__":
    test_ids_and_format()
    test_build()
    test_prior_context_stays_out_of_digest()
    test_anchor_guard()
    test_provenance_and_lint()
    test_flagged_peer_rows()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
