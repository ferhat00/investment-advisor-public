#!/usr/bin/env python3
"""Roster planner (tools/roster.py) and spawn prompts (tools/spawn.py) on synthetic run folders.
Offline; temp folders only."""
import json
import os
import re
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import roster  # noqa: E402
import run_trace as rt  # noqa: E402
import spawn  # noqa: E402
import verdicts  # noqa: E402

FAILURES = []
RESTRICTED = re.compile(r"portfolio_context|size_book|HOUSE_VIEW|DRAFT_CONSENSUS|risk_cocrash|systemic_tail|"
                        r"cluster_stress|book_pca|opt\.json|(?<!valuation_)scenario\.json|trade_stats|prior_context|"
                        r"baseline\.json|DEC-\d")


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"  -- {detail}"))
    if not ok:
        FAILURES.append(name)


def raises(fn, exc=ValueError):
    try:
        fn()
    except exc as e:
        return str(e) or True
    return False


def run(request_type="single-equity", profile="standard", question="Evaluate TEST over 24 months against VWRP.L.",
        files=None):
    tmp = tempfile.mkdtemp()
    rd = os.path.join(tmp, "2026-12-11-TEST")
    os.makedirs(os.path.join(rd, "reports"))
    with open(os.path.join(rd, "run_manifest.json"), "w") as fh:
        json.dump({"run_id": "2026-12-11-TEST", "request_type": request_type, "profile": profile,
                   "roster": {"voting": [], "overlays": [], "redteam": [], "core": []}}, fh)
    with open(os.path.join(rd, "SHARED_DIGEST.md"), "w") as fh:
        fh.write(f"# Digest\n\n**Question:** {question}\n")
    base = {"credit.json": {"net_debt_ebitda": 0.5, "interest_coverage_ebit": 20, "altman_z": 4.0},
            "dividend.json": {"dividend": {"yield_pct": 0.5}},
            "data_pack.json": {"quote": {"pb": 3.0, "op_margin_pct": 15, "short_pct_float": 2, "quote_type": "EQUITY"}},
            "crowding.json": {"short": {"days_to_cover": 2}},
            "sentiment.json": {"market": {"composite_sentiment_percentile": 50}},
            "factors.json": {}, "portfolio_context.json": {}, "analyst.json": {}, "risk.json": {},
            "trade_stats.json": {}, "systemic_tail.json": {}}
    for fn, d in {**base, **(files or {})}.items():
        if d is None:
            continue
        with open(os.path.join(rd, fn), "w") as fh:
            json.dump(d, fh)
    return tmp, rd


DECIDED = {"governance_event": False, "esg_flag": False, "listed_years": 20, "refinancing_24m": False}


def lens(p, seat):
    return next((x for x in p["lenses"] if x["seat"] == seat), {})


def test_plan():
    tmp, rd = run()
    try:
        p = roster.plan(rd, DECIDED)
        check("quiet name: the six-seat lean core, no lens", p["voting"] == roster.core_seats("single-equity")
              and p["core"] == p["voting"] and p["needs_input"] == [], str((p["voting"], p["needs_input"])))
        check("horizon parsed from the digest question", p["inputs"]["horizon_months"] == 24
              and p["input_sources"]["horizon_months"] == "digest question")
        check("traders off on a 24-month horizon", lens(p, "position-trader")["status"] == "off")
        p = roster.plan(rd, {})
        check("an unanswered CIO input is unknown and listed, never silently false",
              lens(p, "activist")["status"] == "unknown" and "governance_event" in p["needs_input"])
    finally:
        shutil.rmtree(tmp)
    tmp, rd = run(files={"credit.json": {"net_debt_ebitda": 3.4, "interest_coverage_ebit": 20, "altman_z": 4}})
    try:
        p = roster.plan(rd, DECIDED)
        check("leveraged name -> credit lens with its reason", "credit" in p["voting"]
              and "net debt/EBITDA" in lens(p, "credit")["reasons"][0], str(lens(p, "credit")))
    finally:
        shutil.rmtree(tmp)
    tmp, rd = run(files={"dividend.json": None, "crowding.json": {"short": {}},
                         "data_pack.json": {"quote": {"pb": 3, "op_margin_pct": 5, "short_pct_float": 1,
                                                      "dividend_yield_pct": 3.1}}})
    try:
        p = roster.plan(rd, DECIDED)
        check("fallback group: quote yield decides when dividend.json is missing", lens(p, "income")["status"] == "on")
        check("a missing vendor field with the other rules false -> off, with the gap noted",
              lens(p, "contrarian")["status"] == "off" and lens(p, "contrarian").get("data_gaps"), str(lens(p, "contrarian")))
    finally:
        shutil.rmtree(tmp)
    tmp, rd = run(question="Evaluate TEST over 3 months against VWRP.L.",
                  files={"credit.json": {"net_debt_ebitda": 3, "interest_coverage_ebit": 2, "altman_z": 1.2},
                         "dividend.json": {"dividend": {"yield_pct": 5}},
                         "data_pack.json": {"quote": {"pb": 0.6, "op_margin_pct": -4, "short_pct_float": 30}}})
    try:
        p = roster.plan(rd, dict(DECIDED, instrument="miner"))
        on = [x["seat"] for x in p["lenses"] if x["status"] == "on"]
        check("standard budget: three lenses, instrument lenses first",
              on == ["esg", "global-macro", "credit"] and p["budget"] == {"max_lenses": 3, "used": 3}, str(on))
        check("the rest are over_budget, not dropped silently",
              {x["seat"] for x in p["lenses"] if x["status"] == "over_budget"} >= {"income", "pe-vc", "swing-trader"})
        check("miner: resources-analyst in the core, no sector-specialist",
              "resources-analyst" in p["core"] and "sector-specialist" not in p["voting"])
        p = roster.plan(rd, dict(DECIDED, instrument="miner"), profile="deep")
        check("deep budget: five lenses", p["budget"]["used"] == 5)
        p = roster.plan(rd, dict(DECIDED, instrument="miner"), force=["value:owner asked"],
                        exclude=["quality:no operating history"])
        check("force-include joins over budget, with its reason", "value" in p["voting"]
              and lens(p, "value")["status"] == "forced" and p["forced"] == {"value": "owner asked"})
        check("exclude removes even a core seat, with its reason", "quality" not in p["core"]
              and "quality" not in p["voting"] and p["excluded"]["quality"])
        check("force without a reason refused", raises(lambda: roster.plan(rd, DECIDED, force=["value"])))
        check("unknown seat refused", raises(lambda: roster.plan(rd, DECIDED, force=["oracle:x"])))
        p = roster.plan(rd, dict(DECIDED, instrument="reit"))
        check("REIT: real-assets leads in place of sector-specialist", "real-assets" in p["core"])
        p = roster.plan(rd, dict(DECIDED, playbook="semis"))
        check("a playbook adds sector-specialist and names it", "sector-specialist" in p["core"]
              and p["playbook"] == "semis")
        p = roster.plan(rd, dict(DECIDED, playbook="semis"), profile="quick")
        check("quick: the explicit five, no lens, no specialist",
              p["voting"] == ["fundamental", "forensic-bear", "quant-researcher", "tail-risk", "passive-index"]
              and p["budget"]["used"] == 0 and p["redteam"] == [], str(p["voting"]))
        path = roster.write(rd, roster.plan(rd, DECIDED))
        man = json.load(open(path))
        check("write: manifest roster carries core / voting / overlays / models / plan",
              man["roster"]["core"] and man["roster"]["overlays"] == ["cro", "wrapper-tax", "trade-historian"]
              and man["roster"]["models"]["tail-risk"] == "opus" and man["roster"]["plan"]["budget"])
        check("lint reads the planned core", verdicts._core_seats(man) == (man["roster"]["core"], True))
    finally:
        shutil.rmtree(tmp)
    check("alias: commodity -> macro-theme", roster.canonical_type("commodity") == "macro-theme")
    check("unknown request type refused", raises(lambda: roster.canonical_type("crypto-yield")))
    for q, want in [("Evaluate X over 6-18 months", 6), ("Evaluate X over 2+ years", 24),
                    ("Evaluate X over a 3+ year horizon", 36), ("Evaluate X against SPY", None)]:
        check(f"horizon {q!r} -> {want}", roster.horizon_months(q) == want, str(roster.horizon_months(q)))


def test_redteam():
    rf = roster.redteam_for
    check("BUY: bear, tail, replication, cro post-draft",
          rf("BUY") == ["redteam-bear", "redteam-tail", "quant-researcher-r2", "cro-postdraft"])
    check("PASS: bull, tail, replication", rf("PASS — no edge") == ["redteam-bull", "redteam-tail", "quant-researcher-r2"])
    check("HOLD is long-leaning: bear, no cro post-draft", rf("HOLD")[0] == "redteam-bear" and "cro-postdraft" not in rf("HOLD"))
    check("quick: the one adversarial seat", rf("WAIT-FOR", profile="quick") == ["redteam-bear"])
    check("portfolio-action: cro post-draft whatever the call", "cro-postdraft" in rf("TRIM", "portfolio-action"))
    check("vocab.REDTEAM_SEATS matches roster.json", set(__import__("vocab").REDTEAM_SEATS) == {
        *roster.config()["redteam"]["adversarial"].values(), *roster.config()["redteam"]["standard"],
        roster.config()["redteam"]["cro_postdraft"]})
    check("vocab.NON_VOTING == roster.json overlays", set(__import__("vocab").NON_VOTING) == set(roster.config()["overlays"]))


def test_spawn():
    tmp, rd = run(files={"credit.json": {"net_debt_ebitda": 3.4, "interest_coverage_ebit": 20, "altman_z": 4},
                         "quarantine.json": {"counts": {"error": 0}, "items": []}})
    try:
        check("spawn refuses an empty roster", raises(lambda: spawn.render(rd, 1)))
        roster.write(rd, roster.plan(rd, dict(DECIDED, playbook="semis")))
        res = spawn.render(rd, 1)
        idx = {p["seat"]: p for p in res["prompts"]}
        man = json.load(open(os.path.join(rd, "run_manifest.json")))
        check("one prompt per voting seat and overlay, plus the baseline",
              set(idx) == set(man["roster"]["voting"]) | set(man["roster"]["overlays"]) | {"baseline"})
        for seat in man["roster"]["voting"]:
            t = res["texts"][seat]
            check(f"{seat}: no restricted name in the round-1 prompt", not RESTRICTED.search(t), RESTRICTED.search(t) and
                  RESTRICTED.search(t).group(0))
            check(f"{seat}: REPORT_PATH line", t.rstrip().endswith(f"REPORT_PATH: {spawn._rel(rd)}/reports/{seat}.md"))
            check(f"{seat}: prompt file written", os.path.isfile(os.path.join(rd, "spawn", seat + ".txt")))
        check("sector-specialist names its playbook", "Active playbook: semis" in res["texts"]["sector-specialist"])
        check("quant-researcher runs in the round-1 batch", idx["quant-researcher"]["batch"] == "round1")
        check("quant-researcher reads the validator's quarantine.json", "quarantine.json" in res["texts"]["quant-researcher"])
        check("other seats do not get quarantine.json (it is in the digest)",
              "quarantine.json" not in res["texts"]["forensic-bear"])
        check("overlays and baseline in the round-1 batch", idx["cro"]["batch"] == "round1"
              and idx["baseline"]["batch"] == "round1" and idx["baseline"]["model"] == "haiku")
        check("overlay gets the house view and book files", "HOUSE_VIEW.md" in res["texts"]["cro"]
              and "portfolio_context.json" in res["texts"]["cro"])
        check("baseline reads only the digest", "SHARED_DIGEST.md" in res["texts"]["baseline"]
              and "HOUSE_VIEW" not in res["texts"]["baseline"] and "baseline.json" in res["texts"]["baseline"])
        check("index.json written", len(json.load(open(os.path.join(rd, "spawn", "index.json")))) == len(idx))
        check("baseline runs on the host's generic agent", idx["baseline"]["subagent_type"] == "general-purpose"
              and [x["subagent_type"] for x in spawn.render_round1(rd, dict(man, platform="kilo"), "q")[0]
                   if x["seat"] == "baseline"] == ["general"])
        real = spawn._template

        def leaky(kind):
            return real(kind) + ("\nSee HOUSE_VIEW.md\n" if kind == "round1" else "")
        spawn._template = leaky
        try:
            check("a template that leaks the house view is refused before anything is written",
                  "isolation" in str(raises(lambda: spawn.render(rd, 1, write=False))))
        finally:
            spawn._template = real
        check("round 2 needs the draft consensus", "DRAFT_CONSENSUS" in str(raises(lambda: spawn.render(rd, 2, "BUY"))))
        open(os.path.join(rd, "DRAFT_CONSENSUS.md"), "w").write("draft")
        check("bull pass needs --source", "--source" in str(raises(lambda: spawn.render(rd, 2, "PASS"))))
        before = json.load(open(os.path.join(rd, "run_manifest.json")))["roster"]["redteam"]
        spawn.render(rd, 2, "BUY", write=False)
        check("dry run leaves roster.redteam alone",
              json.load(open(os.path.join(rd, "run_manifest.json")))["roster"]["redteam"] == before)
        r2 = spawn.render(rd, 2, "PASS", source="fundamental")
        man = json.load(open(os.path.join(rd, "run_manifest.json")))
        check("round 2 sets roster.redteam from the draft", man["roster"]["redteam"] ==
              ["redteam-bull", "redteam-tail", "quant-researcher-r2"] and man["roster"]["draft_call"] == "PASS")
        check("bull prompt names the borrowed seat's report", "reports/fundamental.md" in r2["texts"]["redteam-bull"])
        check("tail pass gets the book files", "portfolio_context.json" in r2["texts"]["redteam-tail"])
        idx = json.load(open(os.path.join(rd, "spawn", "index.json")))
        check("index keeps round 1 and replaces round 2", sum(x["batch"] == "round2" for x in idx) == 3
              and any(x["batch"] == "round1" for x in idx))
    finally:
        shutil.rmtree(tmp)


def test_spawn_posix_paths():
    """Prompts and spawn/index.json carry forward-slash repo-relative paths, the same on every
    system, and run_trace.py reads the run and seat back from each prompt."""
    tmp = tempfile.mkdtemp()
    real_root = spawn.ROOT
    try:
        spawn.ROOT = tmp
        rd = os.path.join(tmp, "theses", "2026-12-11-TEST")
        os.makedirs(os.path.join(rd, "reports"))
        with open(os.path.join(rd, "run_manifest.json"), "w") as fh:
            json.dump({"run_id": "2026-12-11-TEST", "request_type": "single-equity", "profile": "quick",
                       "roster": {"voting": [], "overlays": [], "redteam": [], "core": []}}, fh)
        with open(os.path.join(rd, "SHARED_DIGEST.md"), "w") as fh:
            fh.write("# Digest\n\n**Question:** Evaluate TEST over 24 months.\n")
        roster.write(rd, roster.plan(rd, DECIDED))
        res = spawn.render(rd, 1)
        for seat, text in res["texts"].items():
            check(f"{seat}: run_trace reads the run from the prompt", rt.find_run(text) == "2026-12-11-TEST")
            check(f"{seat}: run_trace reads the seat from the prompt",
                  seat == "baseline" or rt.find_seat(text, "x") == seat)
        idx = json.load(open(os.path.join(rd, "spawn", "index.json")))
        paths = [res["run"], *[x["prompt_file"] for x in idx],
                 *[x["report_path"] for x in idx if x["report_path"]]]
        check("spawn: prompts are backslash-free", all("\\" not in t for t in res["texts"].values()))
        check("spawn: run, prompt_file and report_path are forward-slash repo-relative",
              res["run"] == "theses/2026-12-11-TEST"
              and all(p.startswith("theses/2026-12-11-TEST/") and "\\" not in p for p in paths[1:]), str(paths))
    finally:
        spawn.ROOT = real_root
        shutil.rmtree(tmp)


if __name__ == "__main__":
    test_plan()
    test_redteam()
    test_spawn()
    test_spawn_posix_paths()
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1 if FAILURES else 0)
