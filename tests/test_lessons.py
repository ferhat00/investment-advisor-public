#!/usr/bin/env python3
"""Lessons lifecycle (tools/lessons.py, decision_review close --lesson, prior_context.select_lessons):
ids, append-only events, failure-mode routing, retrieval counts, gc proposals and ranking.
Offline; temp folders only."""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import decision_review as dr  # noqa: E402
import lessons  # noqa: E402
import prior_context as pc  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"  -- {detail}"))
    if not ok:
        FAILURES.append(name)


def raises(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


def entry(dec_id, date, ticker):
    return "\n".join([f"### {dec_id} — {date} — Test entry (thesis)", f"- Ticker(s): {ticker}",
                      "- Ref-price: 100 USD", "- Stance: BUY 2%", "- Review-by: 2027-01-01",
                      "- Decision:", "  - **Call:** x", "- Rationale:", "  - y", "- Context: z",
                      "- Agents/Tools: n/a", "- Kill / invalidation: free text", "- Outcome: open",
                      "- Link: theses/x/THESIS.md", ""])


def setup():
    tmp = tempfile.mkdtemp()
    ddir, theses = os.path.join(tmp, "decisions"), os.path.join(tmp, "theses")
    os.makedirs(ddir)
    os.makedirs(theses)
    ids = {"BABA": "DEC-20261101-100000", "BIDU": "DEC-20261102-100000", "NVDA": "DEC-20261103-100000",
           "1024.HK": "DEC-20261104-100000", "SNOW": "DEC-20261105-100000"}
    for tk, did in ids.items():
        with open(os.path.join(ddir, did + ".md"), "w", encoding="utf-8") as fh:
            fh.write(entry(did, did[4:8] + "-" + did[8:10] + "-" + did[10:12], tk))
    return tmp, ddir, theses, ids


def test_close_routes_and_validates():
    tmp, ddir, _, ids = setup()
    try:
        did = ids["BABA"]
        before = open(os.path.join(ddir, did + ".md"), encoding="utf-8").read()
        check("lesson without failure mode refused",
              raises(lambda: dr.close_entry(ddir, did, "killed: stop", lesson="x", theme="china-internet")))
        check("unknown failure mode refused",
              raises(lambda: dr.close_entry(ddir, did, "killed: stop", lesson="x", failure_mode="bad-luck")))
        check("nothing written on refusal", open(os.path.join(ddir, did + ".md"), encoding="utf-8").read() == before
              and not os.path.exists(os.path.join(ddir, "LESSONS.md")))
        r = dr.close_entry(ddir, did, "killed: stop", lesson="The level was reached on a day the market was shut",
                           theme="china-internet", failure_mode="trigger-never-filled")
        check("route returned (process -> policy-rule)", r["route"]["class"] == "process"
              and r["route"]["route"] == "policy-rule" and r["route"]["action"], str(r.get("route")))
        r = dr.close_entry(ddir, ids["SNOW"], "closed-wrong", lesson="Revenue was read in thousands, not millions",
                           failure_mode="data-error")
        check("data -> tool-fix", r["route"]["route"] == "tool-fix")
        check("a class name is accepted as a mode", lessons.route("exogenous")["route"] == "record-only")
        check("close without a lesson needs no failure mode",
              "route" not in dr.close_entry(ddir, ids["NVDA"], "expired - never filled"))
        fm = json.load(open(os.path.join(ROOT, "config", "failure_modes.json"), encoding="utf-8"))
        check("every mode maps to a known class", all(c in fm["classes"] for c in fm["modes"].values()))
        check("every class has route and action", all(v.get("route") and v.get("action") for v in fm["classes"].values()))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_ids_events_gc():
    tmp, ddir, theses, ids = setup()
    try:
        for tk, text, fm in [("BABA", "Quote the level in the currency of the line that will be bought", "gate-design"),
                             ("BIDU", "Quote the level in the currency of the line that will be bought.", "gate-design"),
                             ("NVDA", "The order was sent the evening before the results", "bought-before-gate"),
                             ("1024.HK", "Read the lease note before adding up net debt", "missed-disclosure")]:
            dr.append_lesson(ddir, ids[tk], tk, text, theme="china-internet" if tk != "NVDA" else "ai-semis",
                             failure_mode=fm, date="2026-11-20")
        rows = lessons.load(ddir)
        lid = {r["tickers"]: r["lesson_id"] for r in rows}
        check("ids are stable and distinct", len(set(lid.values())) == 4
              and lid["BABA"] == lessons.lesson_id(ids["BABA"], "Quote the level in the currency of the line that will be bought"))
        check("all start as candidates", {s["state"] for s in lessons.states(ddir).values()} == {"candidate"})
        g = lessons.gc(ddir, theses, "2026-12-11")
        check("gc proposes the near-duplicate merge (newer into older)",
              [(m["merge"], m["into"]) for m in g["merge"]] == [(lid["BIDU"], lid["BABA"])], str(g["merge"]))
        check("gc retires nothing young", g["retire"] == [])
        import pandas as pd
        dg = dr.digest(ddir, "2026-12-11", log=os.path.join(tmp, "none.md"),
                       closes_fn=lambda t, s: pd.Series(dtype=float))
        md = dr.render_digest_md(dg)
        check("weekly digest lists the merge proposal with its command",
              "## Lesson proposals (1)" in md and f"event {lid['BIDU']} merge --into {lid['BABA']}" in md
              and dg["counts"].get("lesson_gc") is None, md[-600:])
        g = lessons.gc(ddir, theses, "2028-01-01")
        check("gc proposes retiring old never-retrieved lessons (not the merge candidate)",
              {r["retire"] for r in g["retire"]} == {lid["BABA"], lid["NVDA"], lid["1024.HK"]}, str(g["retire"]))
        check("bad event refused", raises(lambda: lessons.append_event(ddir, "L-00000000", "retire", "x"))
              and raises(lambda: lessons.append_event(ddir, lid["BIDU"], "merge", "dup"))
              and raises(lambda: lessons.append_event(ddir, lid["BIDU"], "retire", "  ")))
        lessons.append_event(ddir, lid["BIDU"], "merge", "duplicate", into=lid["BABA"], date="2026-12-11")
        lessons.append_event(ddir, lid["NVDA"], "retire", "now a policy rule", date="2026-12-11")
        lessons.append_event(ddir, lid["1024.HK"], "promote", "recurs", date="2026-12-11")
        st = lessons.states(ddir)
        check("states after events", st[lid["BIDU"]] == {"state": "merged", "into": lid["BABA"], "since": "2026-12-11"}
              and st[lid["NVDA"]]["state"] == "retired" and st[lid["1024.HK"]]["state"] == "promoted", str(st))
        txt = open(os.path.join(ddir, "LESSON_EVENTS.md"), encoding="utf-8").read()
        check("events file has a header and three lines", txt.startswith("# Lesson events") and txt.count("\n- 2026") == 3)
        check("LESSONS.md untouched by events", len(lessons.load(ddir)) == 4)
        # ranking: 0700.HK -> promoted china-internet theme lesson? 1024.HK is a peer and in the cluster
        sel = pc.select_lessons(ddir, "0700.HK", "2026-12-11")
        got = [(x["tickers"], x["match"], x["state"]) for x in sel]
        check("retired and merged lessons skipped", all(x["lesson_id"] not in (lid["BIDU"], lid["NVDA"]) for x in sel), str(got))
        check("peer lessons rank above recent; promoted first within a tier",
              got[:2] == [("1024.HK", "related", "promoted"), ("BABA", "related", "candidate")], str(got))
        sel = pc.select_lessons(ddir, "9988.HK", "2026-12-11")
        check("same issuer through the registry (9988.HK -> BABA lesson)", sel[0]["tickers"] == "BABA"
              and sel[0]["match"] == "same-name", str(sel[:1]))
        sel = pc.select_lessons(ddir, "BABA", "2026-12-11")
        check("theme tag maps to the taxonomy cluster (1024.HK lesson for BABA)",
              ("1024.HK", "theme") in [(x["tickers"], x["match"]) for x in sel], str(sel))
        # retrieval counts come from prior_context.json files in run folders
        out = pc.prior_context("0700.HK", outdir=os.path.join(theses, "2026-12-11-0700.HK"), asof="2026-12-11",
                               prices=False, ddir=ddir, log=os.path.join(tmp, "none.md"), theses=theses)
        os.makedirs(os.path.join(theses, "2026-12-11-0700.HK"), exist_ok=True)
        with open(os.path.join(theses, "2026-12-11-0700.HK", "prior_context.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh)
        used = lessons.retrievals(theses)
        check("retrieval counted per lesson id", used[lid["1024.HK"]] == 1 and used[lid["NVDA"]] == 0, str(used))
        lst = {r["lesson_id"]: r for r in lessons.listing(ddir, theses)}
        check("listing carries state, class and retrievals", lst[lid["1024.HK"]]["retrieved"] == 1
              and lst[lid["1024.HK"]]["failure_class"] == "knowledge" and lst[lid["NVDA"]]["state"] == "retired")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_close_routes_and_validates()
    test_ids_events_gc()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
